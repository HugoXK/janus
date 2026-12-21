from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, List, Optional
from uuid import uuid4

from ..config import Settings
from ..data.licensing import guard_outbound, sources_for_as_of, sources_in_payload
from ..memory.audit import AuditChain
from ..memory.models import utcnow
from ..memory.store import JanusStore
from .redact import refuse_credentials
from .signing import ShareSigner, Verdict, canonical_json, payload_hash

DISCLAIMER = "Janus is research tooling, not investment advice."


def _normalize_as_of(value: datetime | str) -> str:
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(
        str(value).replace("Z", "+00:00")
    )
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise ValueError("as_of must be timezone-aware")
    return stamp.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class ApprovalCard:
    request_id: str
    kind: str
    title: str
    as_of: str
    snapshot_hash: str
    payload_hash: str
    requested_by: str
    status: str
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ShareRequest:
    id: str
    kind: str
    created_at: str
    as_of: str
    snapshot_hash: str
    payload: dict[str, Any]
    status: str
    requested_by: str
    approved_by: Optional[str]
    approved_at: Optional[str]
    envelope: Optional[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def card(self) -> ApprovalCard:
        return ApprovalCard(
            request_id=self.id,
            kind=self.kind,
            title=f"Share {self.kind}",
            as_of=self.as_of,
            snapshot_hash=self.snapshot_hash,
            payload_hash=payload_hash(self.payload),
            requested_by=self.requested_by,
            status=self.status,
            warnings=(
                DISCLAIMER,
                "The payload will be signed at approval time.",
                "The snapshot hash is a claim; it is not verified against a snapshot row.",
            ),
        )


class ShareService:
    """Approval-first sharing with an append-only audit trail.

    A share request exists in ``pending`` until an explicit approval signs the
    envelope. Rejections and approvals both write audit rows.
    """

    def __init__(
        self,
        store: JanusStore,
        signer: Optional[ShareSigner] = None,
        *,
        settings: Settings | None = None,
    ) -> None:
        self.store = store
        self.signer = signer
        self.settings = settings

    def request(
        self,
        *,
        kind: str,
        payload: dict[str, Any],
        as_of: datetime | str,
        snapshot_hash: str,
        requested_by: str = "local",
    ) -> ShareRequest:
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        canonical_json(payload)  # reject NaN/Infinity before anything is stored
        # Before the INSERT and before guard_outbound(): a refused payload must
        # leave no row and no audit event, because the event would hash the value
        # it is refusing (redact.py, #490).
        refuse_credentials(payload, self.settings)
        if not kind:
            raise ValueError("kind must not be empty")
        if not snapshot_hash:
            raise ValueError("snapshot_hash must not be empty")
        as_of_stamp = _normalize_as_of(as_of)
        as_of_value = datetime.fromisoformat(as_of_stamp)
        sources = tuple(
            sorted(
                set(sources_for_as_of(self.store, as_of_value))
                | set(sources_in_payload(payload))
            )
        )
        guard_outbound(
            chain=AuditChain(self.store),
            sources=sources,
            capability="share",
            path="share request",
            settings=self.settings,
            require_provenance=True,
        )
        request_id = uuid4().hex
        created_at = utcnow().isoformat()
        row = {
            "id": request_id,
            "kind": str(kind),
            "created_at": created_at,
            "as_of": as_of_stamp,
            "snapshot_hash": str(snapshot_hash),
            "payload": payload,
            "status": "pending",
            "requested_by": requested_by,
        }
        self.store.connection.execute(
            """
            INSERT INTO share_request
            (id, kind, created_at, as_of, snapshot_hash, payload, status,
             requested_by, approved_by, approved_at, envelope)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
            """,
            (
                row["id"],
                row["kind"],
                row["created_at"],
                row["as_of"],
                row["snapshot_hash"],
                json.dumps(row["payload"], sort_keys=True, default=str),
                row["status"],
                row["requested_by"],
            ),
        )
        self._audit(
            request_id,
            action="requested",
            actor=requested_by,
            detail={"kind": row["kind"], "payload_hash": payload_hash(payload)},
        )
        self.store.connection.commit()
        return self.get(request_id)

    def get(self, request_id: str) -> ShareRequest:
        row = self.store.connection.execute(
            "SELECT * FROM share_request WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown share request: {request_id}")
        return self._row_to_request(row)

    def list(self, status: Optional[str] = None) -> list[ShareRequest]:
        if status is None:
            rows = self.store.connection.execute(
                "SELECT * FROM share_request ORDER BY created_at DESC"
            ).fetchall()
        else:
            rows = self.store.connection.execute(
                "SELECT * FROM share_request WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        return [self._row_to_request(row) for row in rows]

    def approve(
        self,
        request_id: str,
        *,
        approver: str,
        signer: Optional[ShareSigner] = None,
    ) -> ShareRequest:
        signer = signer or self.signer
        if signer is None:
            raise ValueError("a share signer is required for approval")
        with self.store.locked():
            request = self.get(request_id)
            if request.status == "approved":
                if request.approved_by == approver:
                    return request
                raise ValueError(
                    f"share request was already approved by {request.approved_by!r}"
                )
            if request.status == "rejected":
                raise ValueError(f"share request was rejected: {request_id}")
            # A row created before this check existed is still pending; it must
            # not become a signature. The row stays pending and `reject` clears it.
            refuse_credentials(request.payload, self.settings)
            approved_at = utcnow().isoformat()
            envelope = signer.build_envelope(
                kind=request.kind,
                payload=request.payload,
                as_of=request.as_of,
                snapshot_hash=request.snapshot_hash,
                request_id=request.id,
                approved_by=approver,
                approved_at=approved_at,
            )
            cursor = self.store.connection.execute(
                """
                UPDATE share_request
                SET status = 'approved', approved_by = ?, approved_at = ?, envelope = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    approver,
                    approved_at,
                    json.dumps(envelope, sort_keys=True, default=str),
                    request_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    f"share request is no longer pending: {request_id}"
                )
            self._audit(
                request_id,
                action="approved",
                actor=approver,
                detail={"payload_hash": payload_hash(request.payload)},
            )
            self.store.connection.commit()
        return self.get(request_id)

    def reject(self, request_id: str, *, approver: str, reason: str = "") -> ShareRequest:
        request = self.get(request_id)
        if request.status != "pending":
            raise ValueError(f"share request is not pending: {request.status}")
        cursor = self.store.connection.execute(
            "UPDATE share_request SET status = 'rejected', approved_by = ?, "
            "approved_at = ? WHERE id = ? AND status = 'pending'",
            (approver, utcnow().isoformat(), request_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"share request is no longer pending: {request_id}")
        self._audit(
            request_id,
            action="rejected",
            actor=approver,
            detail={"reason": reason},
        )
        self.store.connection.commit()
        return self.get(request_id)

    def verify(
        self,
        envelope: dict[str, Any],
        *,
        request_id: str,
        signer: Optional[ShareSigner] = None,
        now: datetime | None = None,
        revoked_key_ids: Any = None,
    ) -> bool:
        signer = signer or self.signer
        if signer is None:
            raise ValueError("a share signer is required for verification")
        if not request_id:
            raise ValueError("request_id is required to verify a share envelope")
        return signer.verify(
            envelope,
            request_id=request_id,
            now=now,
            revoked_key_ids=revoked_key_ids,
        )

    def accept(
        self,
        envelope: dict[str, Any],
        *,
        request_id: str,
        now: datetime | None = None,
        signer: Optional[ShareSigner] = None,
        actor: str = "local",
        revoked_key_ids: Any = None,
    ) -> Verdict:
        """Consume an envelope once: the nonce row is the replay store.

        ``verify`` answers "is this envelope authentic"; this answers "and may
        it still be used", so a second call with the same envelope is
        ``replayed`` and writes nothing. The nonce is the table's primary key,
        so the decision and the row it authorises cannot be split by a second
        process either; ``store.locked()`` gives two threads in one process the
        same single-winner outcome the primary key gives two processes.

        Evidence is written in the acceptance transaction: the ``share_nonce``
        row always, and a ``share_audit`` ``accepted`` row when this store holds
        the share request the envelope names. A receiving store that never saw
        the request has no row for the audit table's foreign key, so the nonce
        row — which carries the same ``request_id`` — is the record there.
        """

        signer = signer or self.signer
        if signer is None:
            raise ValueError("a share signer is required for acceptance")
        if not request_id:
            raise ValueError("request_id is required to accept a share envelope")
        verdict = signer.check(
            envelope,
            request_id=request_id,
            now=now,
            revoked_key_ids=revoked_key_ids,
        )
        if not verdict.valid:
            # A denial is not acceptance evidence: no nonce row, no audit row.
            return verdict
        nonce = envelope["nonce"]
        accepted_at = (now if now is not None else utcnow()).astimezone(timezone.utc)
        connection = self.store.connection
        with self.store.locked():
            try:
                connection.execute(
                    """
                    INSERT INTO share_nonce (nonce, request_id, accepted_at)
                    VALUES (?, ?, ?)
                    """,
                    (nonce, request_id, accepted_at.isoformat()),
                )
            except sqlite3.IntegrityError:
                connection.rollback()
                return Verdict(
                    "replayed", f"envelope nonce {nonce} was already accepted"
                )
            if self._request_exists(request_id):
                self._audit(
                    request_id,
                    action="accepted",
                    actor=actor,
                    detail={"nonce": nonce},
                )
            connection.commit()
        return verdict

    def _request_exists(self, request_id: str) -> bool:
        row = self.store.connection.execute(
            "SELECT 1 FROM share_request WHERE id = ?", (request_id,)
        ).fetchone()
        return row is not None

    def audit_trail(self, request_id: str) -> List[dict[str, Any]]:
        rows = self.store.connection.execute(
            "SELECT action, actor, at, detail FROM share_audit WHERE request_id = ? ORDER BY id",
            (request_id,),
        ).fetchall()
        return [
            {
                "action": row["action"],
                "actor": row["actor"],
                "at": row["at"],
                "detail": json.loads(row["detail"]),
            }
            for row in rows
        ]

    def _audit(
        self, request_id: str, *, action: str, actor: str, detail: dict[str, Any]
    ) -> None:
        self.store.connection.execute(
            """
            INSERT INTO share_audit (request_id, action, actor, at, detail)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                request_id,
                action,
                actor,
                utcnow().isoformat(),
                json.dumps(detail, sort_keys=True, default=str),
            ),
        )

    @staticmethod
    def _row_to_request(row: Any) -> ShareRequest:
        return ShareRequest(
            id=row["id"],
            kind=row["kind"],
            created_at=row["created_at"],
            as_of=row["as_of"],
            snapshot_hash=row["snapshot_hash"],
            payload=json.loads(row["payload"]),
            status=row["status"],
            requested_by=row["requested_by"],
            approved_by=row["approved_by"],
            approved_at=row["approved_at"],
            envelope=json.loads(row["envelope"]) if row["envelope"] else None,
        )
