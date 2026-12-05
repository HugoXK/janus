"""Portable share bundles: what crosses the wire between two Janus installs (#22).

A :class:`BundleRequest` is the unit a person approves and a receiver accepts. It
names the kind, the subject, the ``as_of`` the sender reasoned from, the payload,
and the identity that asked for it. ``snapshot_sha256`` is the digest of the
canonical payload bytes, so a receiver recomputes it instead of trusting the
envelope: an edited payload changes the digest. The Ed25519 signature
(``janus.share.keys`` / ``janus.share.signing``) covers the whole bundle document
— metadata, ``nonce``, ``issued_at`` and the carried digest — so an attacker
cannot move ``expires_at`` or swap the nonce without breaking the signature.

The signed document is deterministic JSON: sorted keys, no whitespace, UTF-8,
and ``allow_nan=False``. The same request therefore signs and hashes to the same
bytes on every machine, and a payload cannot carry a number no other JSON
implementation can read.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from ..memory.models import UtcModel, utcnow

SPEC_VERSION = "janus-share/1"
SNAPSHOT_ALGORITHM = "sha256"
KINDS = frozenset({"thesis", "forecast"})
APPROVAL_WINDOW = timedelta(hours=24)
# One definition for both envelope families: an HMAC envelope (#460) and a
# bundle request carry the same uuid4-hex nonce, and a verifier that accepted a
# wider spelling on one path would make that path the weaker of the two.
NONCE_PATTERN = re.compile(r"[0-9a-f]{32}")
SIGNED_FIELDS: tuple[str, ...] = (
    "id",
    "kind",
    "subject_id",
    "as_of",
    "payload",
    "snapshot_sha256",
    "requested_at",
    "requested_by",
    "expires_at",
    "issued_at",
    "nonce",
    "spec_version",
)


def canonical_bytes(document: Any) -> bytes:
    """Deterministic UTF-8 bytes for a JSON document (issue #22's definition)."""

    return json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _iso_utc(value: datetime) -> str:
    # The wire form is whole seconds: ``janus-share/1`` has no fractional-second
    # rendering, so an instant carrying microseconds is truncated here and the
    # validator below truncates it on the object too. A document that spells a
    # fraction out therefore re-serialises differently and is ``malformed`` on
    # the receiving side, which is the same rule a sender applies.
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


class BundleRequest(UtcModel):
    """One share request, ready to sign.

    ``nonce`` makes two otherwise identical requests distinct, so a receiver can
    refuse a verbatim replay. ``expires_at`` bounds how long an approval stays
    usable; ``as_of`` is the point-in-time the sender reasoned from, never a
    value after ``requested_at``.
    """

    id: str = Field(default_factory=lambda: uuid4().hex)
    kind: str
    subject_id: str
    as_of: datetime
    payload: dict[str, Any]
    requested_at: datetime = Field(default_factory=utcnow)
    requested_by: str
    expires_at: datetime | None = None
    issued_at: datetime | None = None
    nonce: str = Field(default_factory=lambda: uuid4().hex)
    snapshot_sha256: str = ""

    @field_validator("id", "subject_id", "requested_by", "nonce")
    @classmethod
    def _non_empty(cls, value: str, info: Any) -> str:
        if not value or not value.strip():
            raise ValueError(f"{info.field_name} must not be empty")
        return value

    @field_validator("id", "nonce")
    @classmethod
    def _hex_identifier(cls, value: str, info: Any) -> str:
        # Both fields become parts of the share gate's file layout and audit
        # lines, so the wire form is the uuid4 hex the model mints: no ``/``,
        # no ``..``, no absolute path can arrive through a signed document.
        if not NONCE_PATTERN.fullmatch(value):
            raise ValueError(f"{info.field_name} must be 32 lowercase hex characters")
        return value

    @field_validator("as_of", "requested_at", "expires_at", "issued_at")
    @classmethod
    def _whole_seconds(cls, value: datetime | None) -> datetime | None:
        # ``utcnow()`` carries microseconds; the signed document has whole
        # seconds, so normalise at the model boundary instead of only when
        # rendering, or two code paths would disagree about what was signed.
        return None if value is None else value.replace(microsecond=0)

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        if value not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}, got {value!r}")
        return value

    @model_validator(mode="after")
    def _derive_snapshot(self) -> "BundleRequest":
        expires_at = self.expires_at
        if expires_at is None:
            expires_at = self.requested_at + APPROVAL_WINDOW
            object.__setattr__(self, "expires_at", expires_at)
        if self.issued_at is None:
            object.__setattr__(self, "issued_at", self.requested_at)
        if expires_at <= self.requested_at:
            raise ValueError("expires_at must be after requested_at")
        if self.as_of > self.requested_at:
            raise ValueError("as_of must not be after requested_at")
        expected = hashlib.sha256(canonical_bytes(self.payload)).hexdigest()
        if self.snapshot_sha256 and self.snapshot_sha256 != expected:
            raise ValueError("snapshot_sha256 does not match the canonical payload")
        object.__setattr__(self, "snapshot_sha256", expected)
        return self

    @classmethod
    def new(
        cls,
        *,
        kind: str,
        subject_id: str,
        as_of: datetime | str,
        payload: dict[str, Any],
        requested_by: str,
        requested_at: datetime | str | None = None,
    ) -> "BundleRequest":
        """Build a request whose approval window is exactly 24 hours."""

        moment = requested_at if requested_at is not None else utcnow()
        if isinstance(moment, str):
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        if isinstance(as_of, str):
            as_of = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        return cls(
            kind=kind,
            subject_id=subject_id,
            as_of=as_of,
            payload=payload,
            requested_at=moment,
            requested_by=requested_by,
            expires_at=moment + APPROVAL_WINDOW,
        )

    def signed_view(self) -> dict[str, Any]:
        """The exact document that is signed, digest and spec version included."""

        return {
            "id": self.id,
            "kind": self.kind,
            "subject_id": self.subject_id,
            "as_of": _iso_utc(self.as_of),
            "payload": self.payload,
            "snapshot_sha256": self.snapshot_sha256,
            "requested_at": _iso_utc(self.requested_at),
            "requested_by": self.requested_by,
            "expires_at": _iso_utc(self.expires_at),  # type: ignore[arg-type]
            "issued_at": _iso_utc(self.issued_at),  # type: ignore[arg-type]
            "nonce": self.nonce,
            "spec_version": SPEC_VERSION,
        }

    def signed_bytes(self) -> bytes:
        return canonical_bytes(self.signed_view())

    def bundle_payload(self) -> dict[str, Any]:
        """Transport form: identical to :meth:`signed_view`."""

        return self.signed_view()
