"""Receiving side of a signed share bundle (#22, slice B).

``verify_bundle`` answers whether a document is a valid share request. A
receiver also needs a shape it can branch on and the sender's ``as_of`` without
re-parsing the envelope, so :func:`receive_bundle` wraps verification in a
structured accept/reject result. Every refusal carries one of the existing
codes — ``malformed``, ``invalid_signature``, ``snapshot_mismatch``,
``unknown_signer``, ``revoked`` or ``expired`` — and the trust anchor is always the caller's
pin: the signer a bundle carries is never trusted on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .bundle import BundleRequest
from .signing import SignedBundle, _short_reason, _signed_from_mapping, verify_bundle


@dataclass(frozen=True)
class ReceiveResult:
    """Structured outcome of :func:`receive_bundle`.

    ``status`` is ``valid`` when accepted, otherwise one of the refusal codes.
    ``as_of`` is the sender's canonical ``Z``-suffixed instant on acceptance and
    empty otherwise; ``request`` exposes the validated :class:`BundleRequest`.
    """

    status: str
    reason: str = ""
    request: BundleRequest | None = None
    as_of: str = ""

    @property
    def accepted(self) -> bool:
        return self.status == "valid" and self.request is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status": self.status,
            "reason": self.reason,
            "as_of": self.as_of,
        }


def receive_bundle(
    signed: SignedBundle | Mapping[str, Any],
    trusted: Mapping[str, bytes | str],
    *,
    now: datetime | None = None,
    revoked_fingerprints: Any = None,
) -> ReceiveResult:
    """Verify ``signed`` and return the acceptance verdict plus its ``as_of``.

    ``trusted`` maps a signer fingerprint to that signer's raw 32-byte Ed25519
    public key; an empty mapping is ``unknown_signer``. A signer fingerprint in
    ``revoked_fingerprints`` is ``revoked`` in the verifier's structure ->
    signature -> trust -> revoked -> expiry order. The result never claims
    ``accepted`` unless the signature, the trust anchor, the recomputed snapshot,
    the sender invariants and the expiry all hold.
    """

    # Read the caller's mapping exactly once, before verification, and let both
    # the verifier and this function work from that one snapshot. Re-reading it
    # afterwards would accept a payload nobody signed: a ``dict`` subclass can
    # answer ``payload`` differently on the second access, and the signature only
    # ever covered the first.
    if isinstance(signed, Mapping):
        try:
            envelope = _signed_from_mapping(signed)
        except (TypeError, ValueError, UnicodeError) as exc:
            return ReceiveResult(status="malformed", reason=_short_reason(exc))
    else:
        envelope = signed

    verdict = verify_bundle(
        envelope, trusted, now=now, revoked_fingerprints=revoked_fingerprints
    )
    if not verdict.valid:
        return ReceiveResult(status=verdict.status, reason=verdict.reason)

    # Take the request the verifier built while it held the signed bytes. Never
    # re-read ``envelope.payload`` here: a ``dict`` subclass can answer ``as_of``
    # differently on this second access, and the signature only ever covered the
    # value verification saw (JR3 verdict 6156058933).
    request = verdict.request
    if request is None:
        # verify_bundle sets ``request`` on every valid verdict; this branch is
        # defensive so a future verifier change still produces a verdict rather
        # than an ``AttributeError`` on ``None``.
        return ReceiveResult(
            status="malformed",
            reason="verification accepted the bundle without carrying its request",
        )
    try:
        canonical_as_of = request.signed_view()["as_of"]
    except (TypeError, ValueError, UnicodeError, OverflowError) as exc:
        return ReceiveResult(
            status="malformed",
            reason=f"payload is not a valid share request: {_short_reason(exc)}",
        )
    return ReceiveResult(
        status="valid",
        request=request,
        as_of=canonical_as_of,
    )
