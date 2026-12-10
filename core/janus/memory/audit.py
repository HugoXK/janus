"""Tamper-evident audit chain for the Janus ledger.

Every recorded prediction, settled outcome, share and override can be appended
to a SHA-256 hash chain. A later verification recomputes the chain and compares
it with the live source rows, so a deleted or rewritten row becomes a typed
error instead of silent history drift.

The chain proves *internal* consistency only. It is not a signature: a process
that can write the SQLite file can also drop the append-only triggers. Export a
checkpoint to an external place (the CLI ``janus audit export``) if truncation
of the newest rows matters, and sign that checkpoint with ``janus audit
checkpoint`` when the verifier needs proof of *who* published the head. The
Ed25519 anchor lives in :mod:`janus.memory.audit_sign` and is optional; a store
with no anchor behaves exactly as before.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional, Union

from .models import Outcome, Prediction, utcnow
from .store import JanusStore

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .encryption import Sealer

AUDIT_KINDS = (
    "prediction",
    "outcome",
    "share",
    "override",
    "portfolio_event",
    "comment",
    "thread",
    "license_refusal",
    "license_export_denied",
)


class AuditError(Exception):
    """Base class for audit-chain failures."""


#: The on-disk framing — hash inputs and their length prefix — is part of the
#: stored format. A chain written with a different framing must fail with a
#: typed incompatibility error, not look like tampering.
CHAIN_FORMAT_KEY = "chain_format_version"

#: Set once every existing entry has a row in ``audit_event``, so appends on a
#: pre-migration store get duplicate protection without a full migration.
EVENT_INDEX_KEY = "event_index_version"

#: The explicit backfill marker. ``started_at`` is written before the first
#: append and survives an interrupted run; ``completed_at`` is written when no
#: source row remains unchained.
BACKFILL_STARTED_KEY = "backfill_started_at"
BACKFILL_COMPLETED_KEY = "backfill_completed_at"
BACKFILL_ROWS_KEY = "backfill_rows"

#: Bound on an imported export so a malformed or hostile file cannot exhaust
#: memory before validation starts. Export files are JSON text; 50 MiB holds a
#: very long local chain.
MAX_EXPORT_BYTES = 50 * 1024 * 1024


def _is_anchor_envelope(data: Any) -> bool:
    """True when ``data`` is a signed-anchor envelope, signed or stripped.

    The marker cannot be ``signature`` alone: deleting that key would turn a
    signed anchor back into an accepted unsigned checkpoint. A chain export
    carries ``version: 1`` (an integer), ``chain_format_version`` and ``entries``
    and none of the anchor fields, so it cannot be caught here.
    """

    if not isinstance(data, dict):
        return False
    from .audit_sign import ANCHOR_VERSION  # local: audit_sign imports this module

    if data.get("version") == ANCHOR_VERSION:
        return True
    nested = data.get("checkpoint")
    return isinstance(nested, dict) and any(
        field in data for field in ("signature", "algorithm", "key_id", "signed_at")
    )


class UnsupportedChainVersionError(AuditError):
    """The store or export uses a chain format this build does not read."""

    def __init__(self, found: object, expected: object) -> None:
        self.found = found
        self.expected = expected
        super().__init__(
            f"unsupported audit chain format version {found!r}; "
            f"this build reads {expected!r}"
        )


class AuditExportError(AuditError):
    """An exported chain file is missing, too large, or structurally invalid."""


class ChainGapError(AuditError):
    """A sequence number is missing: at least one row was deleted."""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"audit chain gap: expected seq {expected}, found {actual}"
        )


class EntryHashError(AuditError):
    """A stored entry no longer matches its recomputed hash."""

    def __init__(self, seq: int, detail: str = "entry hash mismatch") -> None:
        self.seq = seq
        super().__init__(f"audit entry {seq}: {detail}")


class SourceDriftError(AuditError):
    """A source row (prediction/outcome) differs from its audited payload."""

    def __init__(self, kind: str, ref_id: str, *, seq: Optional[int] = None) -> None:
        self.kind = kind
        self.ref_id = ref_id
        self.seq = seq
        prefix = f"audit entry {seq}: " if seq is not None else ""
        super().__init__(
            f"{prefix}audited {kind} {ref_id} differs from the recorded payload"
        )


class SourceMissingError(AuditError):
    """A source row referenced by the chain no longer exists."""

    def __init__(self, kind: str, ref_id: str, *, seq: Optional[int] = None) -> None:
        self.kind = kind
        self.ref_id = ref_id
        self.seq = seq
        prefix = f"audit entry {seq}: " if seq is not None else ""
        super().__init__(f"{prefix}audited {kind} {ref_id} is missing")


class DuplicateEntryError(AuditError):
    """The same event is already chained; appending it again is not a no-op."""

    def __init__(self, kind: str, ref_id: str, seq: int) -> None:
        self.kind = kind
        self.ref_id = ref_id
        self.seq = seq
        super().__init__(
            f"duplicate audit event {kind} {ref_id}: already chained at seq {seq}"
        )


class UnchainedRowError(AuditError):
    """A source row exists that the chain never recorded (opt-in completeness scan)."""

    def __init__(self, kind: str, ref_id: str) -> None:
        self.kind = kind
        self.ref_id = ref_id
        super().__init__(f"{kind} {ref_id} has no audit entry")


class CheckpointMismatchError(AuditError):
    """The chain no longer matches an exported checkpoint (e.g. tail truncation)."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"audit checkpoint mismatch: {detail}")


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    kind: str
    ref_id: str
    recorded_at: datetime
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True)
class AuditCheckpoint:
    """A hash commitment to a chain prefix."""

    count: int
    head_seq: int
    head_hash: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "head_seq": self.head_seq,
            "head_hash": self.head_hash,
        }


@dataclass(frozen=True)
class AuditReport:
    count: int
    head_seq: int
    head_hash: str
    backfilled: bool = False


@dataclass(frozen=True)
class BackfillRow:
    """One source row the backfill chained (or would chain on a dry run)."""

    kind: str
    ref_id: str
    seq: int
    recorded_at: datetime


@dataclass(frozen=True)
class BackfillReport:
    dry_run: bool
    appended: tuple[BackfillRow, ...]
    skipped: tuple[tuple[str, str], ...]
    started_at: Optional[str]
    head_seq: int
    head_hash: str


def canonical_json(payload: Mapping[str, Any]) -> str:
    """Deterministic JSON text used as hash input and storage format."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _event_key(kind: str, ref_id: str, payload: Mapping[str, Any]) -> str:
    """Idempotency key over ``(kind, ref_id, canonical plaintext payload)``.

    The key covers the plaintext event, never the stored body. On an encrypted
    store every seal draws a fresh nonce, so a key over the ciphertext would
    never repeat and the duplicate guard would silently allow the same event
    twice. Rows written before this index existed are unsealed before they are
    keyed, so a legacy store keeps the same guard.
    """

    material = canonical_json(
        {"kind": kind, "ref_id": ref_id, "payload": dict(payload)}
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _unsealed_payload(
    kind: str,
    ref_id: str,
    payload: Mapping[str, Any],
    sealer: Optional[Sealer],
) -> dict[str, Any]:
    """Return the plaintext payload of a stored row.

    Plaintext entries written before encryption stay readable: only tokens are
    unsealed. The ciphertext is bound to ``audit.<kind>:<ref_id>``.
    """

    plain = dict(payload)
    if sealer is None:
        return plain
    value = plain.get("target")
    if isinstance(value, str) and sealer.is_sealed(value):
        plain["target"] = sealer.unseal(
            value, context=f"audit.{kind}:{ref_id}"
        ).decode("utf-8")
    realized = plain.get("realized_value")
    if isinstance(realized, str) and sealer.is_sealed(realized):
        plain["realized_value"] = json.loads(
            sealer.unseal(realized, context=f"audit.{kind}:{ref_id}").decode("utf-8")
        )
    return plain


def prediction_payload(prediction: Prediction) -> dict[str, Any]:
    """Immutable fields of a prediction.

    ``outcome_id`` is excluded: settlement is the one allowed mutation and must
    not invalidate an ex-ante forecast record.
    """

    payload = prediction.model_dump(mode="json")
    payload.pop("outcome_id", None)
    return payload


def outcome_payload(outcome: Outcome) -> dict[str, Any]:
    return outcome.model_dump(mode="json")


def _recorded_at_text(value: datetime) -> str:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError("recorded_at must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def _stored_stamp(value: Any) -> datetime:
    """Parse a source-row timestamp stored by SQLite; naive means UTC."""

    stamp = datetime.fromisoformat(str(value))
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


class AuditChain:
    """Append-only SHA-256 chain over recorded research events."""

    GENESIS = "0" * 64
    AUDIT_VERSION = 1
    CHAIN_FORMAT_VERSION = 1

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def stored_chain_version(self) -> int:
        """Read the persisted framing version; a missing marker is version 1."""

        row = self.store.connection.execute(
            "SELECT value FROM audit_meta WHERE key = ?", (CHAIN_FORMAT_KEY,)
        ).fetchone()
        if row is None:
            return self.CHAIN_FORMAT_VERSION
        try:
            return int(str(row["value"]))
        except (TypeError, ValueError):
            raise UnsupportedChainVersionError(
                row["value"], self.CHAIN_FORMAT_VERSION
            ) from None

    def _require_supported_chain(self) -> None:
        found = self.stored_chain_version()
        if found != self.CHAIN_FORMAT_VERSION:
            raise UnsupportedChainVersionError(found, self.CHAIN_FORMAT_VERSION)

    # ------------------------------------------------------------------
    # Append
    # ------------------------------------------------------------------
    def append(
        self,
        kind: str,
        ref_id: str,
        payload: Mapping[str, Any],
        *,
        recorded_at: Optional[datetime] = None,
        commit: bool = True,
    ) -> AuditEntry:
        with self.store.locked():
            connection = self.store.connection
            # Check the framing under the same transaction that writes. The
            # process lock is not enough on its own: another connection (a
            # second store object, another process) is not party to it and can
            # migrate the store between the check and the insert. Taking the
            # write lock first makes "the version I validated" and "the version
            # I write under" the same transaction.
            started = not connection.in_transaction
            if started:
                connection.execute("BEGIN IMMEDIATE")
            try:
                self._require_supported_chain()
                if kind not in AUDIT_KINDS:
                    raise ValueError(f"unsupported audit kind: {kind}")
                stamp = _recorded_at_text(recorded_at or utcnow())
                body = canonical_json(self._sealed_payload(kind, ref_id, payload))
                event_key = _event_key(kind, ref_id, payload)
                self._ensure_event_index()
                duplicate = connection.execute(
                    "SELECT seq FROM audit_event WHERE event_key = ?", (event_key,)
                ).fetchone()
                if duplicate is not None:
                    raise DuplicateEntryError(kind, ref_id, int(duplicate["seq"]))

                row = connection.execute(
                    "SELECT seq, entry_hash FROM audit_entry ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                seq = 1 if row is None else int(row["seq"]) + 1
                prev_hash = self.GENESIS if row is None else str(row["entry_hash"])
                entry_hash = self._hash(seq, kind, ref_id, stamp, body, prev_hash)
                connection.execute(
                    """
                    INSERT INTO audit_entry
                    (seq, kind, ref_id, recorded_at, payload, prev_hash, entry_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (seq, kind, ref_id, stamp, body, prev_hash, entry_hash),
                )
                connection.execute(
                    """
                    INSERT INTO audit_event (event_key, seq, kind, ref_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (event_key, seq, kind, ref_id),
                )
                if commit:
                    connection.commit()
            except Exception:
                # Only unwind the transaction this call opened; a caller's
                # transaction is the caller's to end.
                if started:
                    connection.rollback()
                raise

        return AuditEntry(
            seq=seq,
            kind=kind,
            ref_id=ref_id,
            recorded_at=datetime.fromisoformat(stamp),
            payload=json.loads(body),
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

    def record_share(
        self,
        ref_id: str,
        payload: Mapping[str, Any],
        *,
        recorded_at: Optional[datetime] = None,
    ) -> AuditEntry:
        """Audit a shared bundle at the sharing boundary (JAN-043)."""

        return self.append("share", ref_id, payload, recorded_at=recorded_at)

    def record_override(
        self,
        ref_id: str,
        payload: Mapping[str, Any],
        *,
        recorded_at: Optional[datetime] = None,
    ) -> AuditEntry:
        """Audit a manual override, e.g. an operator decision on a forecast."""

        return self.append("override", ref_id, payload, recorded_at=recorded_at)

    # ------------------------------------------------------------------
    # Backfill and idempotency
    # ------------------------------------------------------------------
    def _meta(self, key: str) -> Optional[str]:
        row = self.store.connection.execute(
            "SELECT value FROM audit_meta WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def _set_meta(self, key: str, value: str) -> None:
        self.store.connection.execute(
            "INSERT OR REPLACE INTO audit_meta(key, value) VALUES (?, ?)",
            (key, value),
        )

    def _ensure_event_index(self) -> None:
        """Give pre-existing entries an idempotency key exactly once.

        The stored payload is unsealed first, because the key covers the
        plaintext event: sealing is randomised, so keying the ciphertext would
        leave the guard inert on an encrypted store. A legacy store still gets
        duplicate protection for events chained before ``audit_event`` existed.
        """

        if self._meta(EVENT_INDEX_KEY) == "1":
            return
        rows = self.store.connection.execute(
            "SELECT seq, kind, ref_id, payload FROM audit_entry ORDER BY seq ASC"
        ).fetchall()
        for row in rows:
            self.store.connection.execute(
                """
                INSERT OR IGNORE INTO audit_event (event_key, seq, kind, ref_id)
                VALUES (?, ?, ?, ?)
                """,
                (
                    _event_key(
                        str(row["kind"]),
                        str(row["ref_id"]),
                        _unsealed_payload(
                            str(row["kind"]),
                            str(row["ref_id"]),
                            json.loads(str(row["payload"])),
                            self.store.sealer,
                        ),
                    ),
                    int(row["seq"]),
                    str(row["kind"]),
                    str(row["ref_id"]),
                ),
            )
        self._set_meta(EVENT_INDEX_KEY, "1")

    def backfill_started_at(self) -> Optional[str]:
        return self._meta(BACKFILL_STARTED_KEY)

    def _source_candidates(self) -> tuple[
        list[tuple[datetime, str, str]], list[tuple[str, str]]
    ]:
        audited = {
            (str(row["kind"]), str(row["ref_id"]))
            for row in self.store.connection.execute(
                "SELECT kind, ref_id FROM audit_entry"
            ).fetchall()
        }
        candidates: list[tuple[datetime, str, str]] = []
        skipped: list[tuple[str, str]] = []
        for kind, table, column in (
            ("outcome", "outcome", "realized_at"),
            ("prediction", "prediction", "created_at"),
        ):
            rows = self.store.connection.execute(
                f"SELECT id, {column} FROM {table}"  # noqa: S608  # table and column come from the literal tuple in this loop
            ).fetchall()
            for row in rows:
                ref_id = str(row["id"])
                if (kind, ref_id) in audited:
                    skipped.append((kind, ref_id))
                else:
                    candidates.append((_stored_stamp(row[column]), kind, ref_id))
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        skipped.sort()
        return candidates, skipped

    def _plan_backfill(
        self,
    ) -> tuple[list[tuple[datetime, str, str, int]], list[tuple[str, str]], int, str]:
        candidates, skipped = self._source_candidates()
        head = self.store.connection.execute(
            "SELECT seq, recorded_at, entry_hash FROM audit_entry "
            "ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if head is None:
            last: Optional[datetime] = None
            seq = 0
            head_hash = self.GENESIS
        else:
            last = _stored_stamp(head["recorded_at"])
            seq = int(head["seq"])
            head_hash = str(head["entry_hash"])

        planned: list[tuple[datetime, str, str, int]] = []
        for stamp, kind, ref_id in candidates:
            # Keep recorded_at strictly increasing so `entries(as_of)` stays a
            # contiguous prefix. A pre-migration row can be older than the head
            # or than its predecessor; that only moves the attestation time
            # forward by a microsecond, never the source payload.
            if last is not None and stamp <= last:
                stamp = last + timedelta(microseconds=1)
            seq += 1
            planned.append((stamp, kind, ref_id, seq))
            last = stamp
        return planned, skipped, seq, head_hash

    def _source_payload(self, kind: str, ref_id: str) -> dict[str, Any]:
        if kind == "prediction":
            prediction = self.store.get_prediction(ref_id)
            if prediction is None:
                raise SourceMissingError(kind, ref_id)
            return prediction_payload(prediction)
        outcome = self.store.get_outcome(ref_id)
        if outcome is None:
            raise SourceMissingError(kind, ref_id)
        return outcome_payload(outcome)

    def backfill(self, *, dry_run: bool = False) -> BackfillReport:
        """Chain prediction/outcome rows written before the audit migration.

        Ordering is ``(source timestamp, kind, id)``. Each entry is committed as
        it is appended, so an interrupted run leaves a durable, verifiable
        prefix and a re-run resumes without a duplicate. ``dry_run`` computes
        the same plan without writing the chain or the marker.
        """

        self._require_supported_chain()
        planned, skipped, head_seq, head_hash = self._plan_backfill()
        if dry_run:
            return BackfillReport(
                dry_run=True,
                appended=tuple(
                    BackfillRow(kind, ref_id, seq, stamp)
                    for stamp, kind, ref_id, seq in planned
                ),
                skipped=tuple(skipped),
                started_at=self._meta(BACKFILL_STARTED_KEY),
                head_seq=head_seq,
                head_hash=head_hash,
            )

        with self.store.locked():
            self._ensure_event_index()
            started_at = self._meta(BACKFILL_STARTED_KEY)
            if started_at is None:
                started_at = _recorded_at_text(utcnow())
                self._set_meta(BACKFILL_STARTED_KEY, started_at)
            self.store.connection.commit()

        appended: list[BackfillRow] = []
        for stamp, kind, ref_id, _planned_seq in planned:
            entry = self.append(
                kind,
                ref_id,
                self._source_payload(kind, ref_id),
                recorded_at=stamp,
            )
            appended.append(
                BackfillRow(kind, ref_id, entry.seq, entry.recorded_at)
            )

        with self.store.locked():
            head = self.store.connection.execute(
                "SELECT seq, entry_hash FROM audit_entry ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            self._set_meta(BACKFILL_COMPLETED_KEY, _recorded_at_text(utcnow()))
            self._set_meta(
                BACKFILL_ROWS_KEY,
                str(
                    int(
                        self.store.connection.execute(
                            "SELECT COUNT(*) FROM audit_entry "
                            "WHERE kind IN ('prediction', 'outcome')"
                        ).fetchone()[0]
                    )
                ),
            )
            self.store.connection.commit()
            head_seq = 0 if head is None else int(head["seq"])
            head_hash = self.GENESIS if head is None else str(head["entry_hash"])

        return BackfillReport(
            dry_run=False,
            appended=tuple(appended),
            skipped=tuple(skipped),
            started_at=started_at,
            head_seq=head_seq,
            head_hash=head_hash,
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    def entries(
        self, *, as_of: Optional[datetime] = None
    ) -> list[AuditEntry]:
        """Entries in chain order, optionally cut to a contiguous as-of prefix.

        ``as_of`` stops at the first entry recorded after the cutoff, so the
        result is always a prefix a checkpoint can commit to. A backdated entry
        appended later cannot pull itself into an earlier prefix and cannot
        leave a gap in the exported sequence.
        """

        rows = self.store.connection.execute(
            "SELECT * FROM audit_entry ORDER BY seq ASC"
        ).fetchall()
        entries = [self._row_to_entry(row) for row in rows]
        if as_of is None:
            return entries
        limit = as_of.astimezone(timezone.utc)
        prefix: list[AuditEntry] = []
        for entry in entries:
            if entry.recorded_at > limit:
                break
            prefix.append(entry)
        return prefix

    def checkpoint(self, *, as_of: Optional[datetime] = None) -> AuditCheckpoint:
        # A checkpoint is the published signature of the chain, so it refuses a
        # store written under another framing exactly as verify() and export()
        # do. head() forwards here and inherits the guard. The check lives here
        # rather than in entries(), which stays a pure read for callers that
        # have already guarded.
        self._require_supported_chain()
        entries = self.entries(as_of=as_of)
        if not entries:
            return AuditCheckpoint(count=0, head_seq=0, head_hash=self.GENESIS)
        return AuditCheckpoint(
            count=len(entries),
            head_seq=entries[-1].seq,
            head_hash=entries[-1].entry_hash,
        )

    def head(self) -> AuditCheckpoint:
        return self.checkpoint()

    # ------------------------------------------------------------------
    # Verify
    # ------------------------------------------------------------------
    def verify(
        self,
        *,
        checkpoint: Optional[AuditCheckpoint] = None,
        require_complete: bool = False,
        as_of: Optional[datetime] = None,
    ) -> AuditReport:
        """Recompute the chain, or the contiguous prefix recorded by ``as_of``.

        On a prefix the verdict and the reported ``head_*`` fields describe
        that prefix, never the global head — a later tamper cannot change an
        earlier conclusion and the head cannot claim entries the cut hid
        (#523). ``checkpoint``/``require_complete`` are the caller's business
        on a prefix; the CLI refuses to mix them.
        """

        with self.store.locked():
            self._require_supported_chain()
            entries = self.entries(as_of=as_of)
            expected_seq = 1
            prev_hash = self.GENESIS
            for entry in entries:
                if entry.seq != expected_seq:
                    raise ChainGapError(expected_seq, entry.seq)
                recomputed = self._hash(
                    entry.seq,
                    entry.kind,
                    entry.ref_id,
                    entry.recorded_at.isoformat(),
                    canonical_json(entry.payload),
                    entry.prev_hash,
                )
                if recomputed != entry.entry_hash:
                    raise EntryHashError(entry.seq)
                if entry.prev_hash != prev_hash:
                    raise EntryHashError(entry.seq, "previous hash does not link")
                self._check_source(entry)
                prev_hash = entry.entry_hash
                expected_seq += 1

            if require_complete:
                self._check_completeness(entries)

        if checkpoint is not None:
            self._check_checkpoint(entries, checkpoint)

        head = entries[-1] if entries else None
        return AuditReport(
            count=len(entries),
            head_seq=head.seq if head is not None else 0,
            head_hash=head.entry_hash if head is not None else self.GENESIS,
            backfilled=self._meta(BACKFILL_STARTED_KEY) is not None,
        )

    def _check_completeness(self, entries: list[AuditEntry]) -> None:
        """Fail when a prediction or outcome has no chained row.

        Opt-in because pre-migration rows and rows written around the ledger
        API are legitimately outside the chain on older stores.
        """

        audited = {(entry.kind, entry.ref_id) for entry in entries}
        for kind in ("prediction", "outcome"):
            rows = self.store.connection.execute(
                f"SELECT id FROM {kind}"  # noqa: S608  # kind iterates the literal ('prediction', 'outcome') tuple
            ).fetchall()
            for row in rows:
                ref_id = str(row["id"])
                if (kind, ref_id) not in audited:
                    raise UnchainedRowError(kind, ref_id)

    def _sealed_payload(
        self, kind: str, ref_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Seal the sensitive fields of a ledger payload before chaining it.

        The chain stores the same fields the store seals: ``prediction.target``
        and ``outcome.realized_value``. The ciphertext is bound to
        ``audit.<kind>:<ref_id>`` so it cannot be swapped between entries.
        """

        sealer = self.store.sealer
        if sealer is None:
            return dict(payload)
        sealed = dict(payload)
        if kind == "prediction" and "target" in sealed:
            sealed["target"] = sealer.seal(
                str(sealed["target"]).encode("utf-8"),
                context=f"audit.{kind}:{ref_id}",
            )
        elif kind == "outcome" and "realized_value" in sealed:
            sealed["realized_value"] = sealer.seal(
                canonical_json(sealed["realized_value"]).encode("utf-8"),
                context=f"audit.{kind}:{ref_id}",
            )
        return sealed

    def _plain_payload(self, entry: AuditEntry) -> dict[str, Any]:
        """Unseal a stored payload for the live-source comparison."""

        return _unsealed_payload(
            entry.kind, entry.ref_id, entry.payload, self.store.sealer
        )

    def _check_source(self, entry: AuditEntry) -> None:
        if entry.kind == "prediction":
            prediction = self.store.get_prediction(entry.ref_id)
            if prediction is None:
                raise SourceMissingError(entry.kind, entry.ref_id, seq=entry.seq)
            current = prediction_payload(prediction)
        elif entry.kind == "outcome":
            outcome = self.store.get_outcome(entry.ref_id)
            if outcome is None:
                raise SourceMissingError(entry.kind, entry.ref_id, seq=entry.seq)
            prediction = self.store.get_prediction(outcome.prediction_id)
            if prediction is None or prediction.outcome_id != outcome.id:
                raise SourceDriftError(entry.kind, entry.ref_id, seq=entry.seq)
            current = outcome_payload(outcome)
        else:
            # Shares and overrides are audited payloads; no live source table
            # exists yet, so the chain itself is the record.
            return
        if canonical_json(current) != canonical_json(self._plain_payload(entry)):
            raise SourceDriftError(entry.kind, entry.ref_id, seq=entry.seq)

    def _check_checkpoint(
        self, entries: list[AuditEntry], checkpoint: AuditCheckpoint
    ) -> None:
        if checkpoint.head_seq == 0:
            if entries:
                raise CheckpointMismatchError("checkpoint is empty but the chain is not")
            return
        if len(entries) < checkpoint.head_seq:
            raise CheckpointMismatchError(
                f"chain has {len(entries)} entries, checkpoint committed {checkpoint.head_seq}"
            )
        actual = entries[checkpoint.head_seq - 1].entry_hash
        if actual != checkpoint.head_hash:
            raise CheckpointMismatchError(
                f"head hash at seq {checkpoint.head_seq} does not match"
            )
        if checkpoint.count != checkpoint.head_seq:
            raise CheckpointMismatchError("count does not match head_seq")

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def export(
        self,
        path: Union[str, Path],
        *,
        as_of: Optional[datetime] = None,
    ) -> AuditCheckpoint:
        self._require_supported_chain()
        entries = self.entries(as_of=as_of)
        checkpoint = self.checkpoint(as_of=as_of)
        payload = {
            "version": self.AUDIT_VERSION,
            "chain_format_version": self.CHAIN_FORMAT_VERSION,
            "as_of": _recorded_at_text(as_of) if as_of is not None else None,
            "checkpoint": checkpoint.as_dict(),
            "entries": [
                {
                    "seq": entry.seq,
                    "kind": entry.kind,
                    "ref_id": entry.ref_id,
                    "recorded_at": entry.recorded_at.isoformat(),
                    "payload": entry.payload,
                    "prev_hash": entry.prev_hash,
                    "entry_hash": entry.entry_hash,
                }
                for entry in entries
            ],
        }
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return checkpoint

    @classmethod
    def verify_export(cls, path: Union[str, Path]) -> AuditReport:
        """Verify an exported chain file without a live store.

        The file is untrusted: its size is capped before it is read, every
        structural field is type-checked, and malformed input raises
        :class:`AuditExportError` instead of a bare ``KeyError``/``TypeError``.
        """

        target = Path(path)
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise AuditExportError(f"cannot read audit export: {exc}") from exc
        if size > MAX_EXPORT_BYTES:
            raise AuditExportError(
                f"audit export is {size} bytes, over the {MAX_EXPORT_BYTES}-byte cap"
            )
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise AuditExportError(f"cannot read audit export: {exc}") from exc
        if len(raw) > MAX_EXPORT_BYTES:
            raise AuditExportError(
                f"audit export grew to {len(raw)} bytes, over the "
                f"{MAX_EXPORT_BYTES}-byte cap"
            )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuditExportError(f"invalid audit export: {exc}") from exc
        if not isinstance(data, dict):
            raise AuditExportError("invalid audit export: top level is not an object")

        version = data.get("version")
        if version != cls.AUDIT_VERSION:
            raise AuditExportError(
                f"unsupported audit export version {version!r}; "
                f"this build reads {cls.AUDIT_VERSION!r}"
            )
        # Exports written before the marker existed are format 1 by definition;
        # every export this build writes carries the field.
        chain_version = data.get("chain_format_version", 1)
        if chain_version != cls.CHAIN_FORMAT_VERSION:
            raise UnsupportedChainVersionError(
                chain_version, cls.CHAIN_FORMAT_VERSION
            )

        entries = data.get("entries")
        if not isinstance(entries, list):
            raise AuditExportError("malformed audit export: entries must be a list")

        required = {
            "seq",
            "kind",
            "ref_id",
            "recorded_at",
            "payload",
            "prev_hash",
            "entry_hash",
        }
        prev_hash = cls.GENESIS
        expected_seq = 1
        for offset, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise AuditExportError(
                    f"malformed audit export: entry {offset} is not an object"
                )
            missing = required - set(entry)
            if missing:
                raise AuditExportError(
                    f"malformed audit export: entry {offset} is missing "
                    + ", ".join(sorted(missing))
                )
            seq = entry["seq"]
            if not isinstance(seq, int) or isinstance(seq, bool):
                raise AuditExportError(
                    f"malformed audit export: entry {offset} seq must be an integer"
                )
            if not isinstance(entry["payload"], dict):
                raise AuditExportError(
                    f"malformed audit export: entry {offset} payload must be an object"
                )
            for name in ("kind", "ref_id", "recorded_at", "prev_hash", "entry_hash"):
                if not isinstance(entry[name], str):
                    raise AuditExportError(
                        f"malformed audit export: entry {offset} {name} must be a string"
                    )
            if seq != expected_seq:
                raise ChainGapError(expected_seq, seq)
            recomputed = cls._hash(
                seq,
                entry["kind"],
                entry["ref_id"],
                entry["recorded_at"],
                canonical_json(entry["payload"]),
                entry["prev_hash"],
            )
            if recomputed != entry["entry_hash"]:
                raise EntryHashError(seq)
            if entry["prev_hash"] != prev_hash:
                raise EntryHashError(seq, "previous hash does not link")
            prev_hash = entry["entry_hash"]
            expected_seq += 1

        stored = data.get("checkpoint")
        if not isinstance(stored, dict):
            raise AuditExportError("malformed audit export: checkpoint is missing")
        for name in ("count", "head_seq", "head_hash"):
            if name not in stored:
                raise AuditExportError(
                    f"malformed audit export: checkpoint is missing {name}"
                )
        for name in ("count", "head_seq"):
            if not isinstance(stored[name], int) or isinstance(stored[name], bool):
                raise AuditExportError(
                    f"malformed audit export: checkpoint {name} must be an integer"
                )
        if not isinstance(stored["head_hash"], str):
            raise AuditExportError(
                "malformed audit export: checkpoint head_hash must be a string"
            )
        actual: dict[str, Any] = {
            "count": len(entries),
            "head_seq": entries[-1]["seq"] if entries else 0,
            "head_hash": entries[-1]["entry_hash"] if entries else cls.GENESIS,
        }
        if stored != actual:
            raise CheckpointMismatchError("exported checkpoint does not match its entries")
        return AuditReport(
            count=int(actual["count"]),
            head_seq=int(actual["head_seq"]),
            head_hash=str(actual["head_hash"]),
        )

    @classmethod
    def checkpoint_from_file(
        cls, path: Union[str, Path], *, allow_signed: bool = False
    ) -> AuditCheckpoint:
        """Read a checkpoint from an export or a bare checkpoint file.

        The values are not verified here; run ``verify_export`` first when the
        file is untrusted. A signed anchor is refused by name instead of
        silently returning the nested checkpoint: without a public key the
        caller would compare an unsigned copy of a file it believes it
        verified. The refusal keys on the anchor *shape*, not on the presence of
        ``signature``, because deleting that one key must not downgrade a signed
        anchor to an accepted unsigned checkpoint. Re-signing passes
        ``allow_signed=True``, because that path deliberately reads the
        checkpoint to wrap it in a new signature.
        """

        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if not allow_signed and _is_anchor_envelope(data):
                raise AuditError(
                    f"--checkpoint {path} is a signed anchor; pass --public-key"
                )
            raw = data.get("checkpoint", data)
            return AuditCheckpoint(
                count=int(raw["count"]),
                head_seq=int(raw["head_seq"]),
                head_hash=str(raw["head_hash"]),
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            # AuditError is deliberately absent: the anchor refusal above must
            # keep its own message instead of becoming "invalid checkpoint file".
            raise AuditError(f"invalid checkpoint file: {exc}") from exc

    # ------------------------------------------------------------------
    # Hashing helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _hash(
        seq: int,
        kind: str,
        ref_id: str,
        recorded_at: str,
        payload_text: str,
        prev_hash: str,
    ) -> str:
        parts = [str(seq), kind, ref_id, recorded_at, prev_hash, payload_text]
        material = "".join(f"{len(part)}:{part}" for part in parts)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _row_to_entry(row: Any) -> AuditEntry:
        return AuditEntry(
            seq=int(row["seq"]),
            kind=str(row["kind"]),
            ref_id=str(row["ref_id"]),
            recorded_at=datetime.fromisoformat(str(row["recorded_at"])),
            payload=json.loads(row["payload"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
        )
