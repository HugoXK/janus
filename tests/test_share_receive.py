"""Receiving side of a share bundle (#22, slice B)."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest

from janus.share import (
    Identity,
    canonical_bytes,
    receive_bundle,
    sign_bundle,
)
from janus.share.bundle import BundleRequest
from janus.share.signing import SignedBundle

THESIS_PAYLOAD = {
    "thesis_id": "th-001",
    "as_of": "2026-01-15T00:00:00Z",
    "horizon_days": 30,
    "direction": "long",
    "rationale": "LNG contract backlog",
    "confidence": 0.62,
}
REQUESTED_AT = datetime(2026, 1, 15, tzinfo=timezone.utc)
AS_OF = "2026-01-15T00:00:00Z"


def _request() -> BundleRequest:
    return BundleRequest(
        id="0123456789abcdef0123456789abcdef",
        kind="thesis",
        subject_id="th-001",
        as_of=REQUESTED_AT,
        payload=dict(THESIS_PAYLOAD),
        requested_at=REQUESTED_AT,
        requested_by="alice",
        expires_at=REQUESTED_AT + timedelta(days=1),
        nonce="fedcba9876543210fedcba9876543210",
    )


def _identity() -> Identity:
    return Identity.from_seed(bytes(range(32)))


def _trusted(identity: Identity) -> dict[str, bytes]:
    return {identity.fingerprint(): identity.public_key_bytes()}


def _resign(payload: dict, identity: Identity) -> SignedBundle:
    return SignedBundle(
        payload=payload,
        signer={
            "algorithm": "ed25519",
            "public_key": identity.public_key_b64(),
            "fingerprint": identity.fingerprint(),
        },
        signature=base64.b64encode(identity.sign(canonical_bytes(payload))).decode("ascii"),
    )


def test_receive_accepts_a_signed_bundle_and_carries_as_of() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)

    result = receive_bundle(signed.to_dict(), _trusted(identity), now=REQUESTED_AT)

    assert result.status == "valid"
    assert result.accepted is True
    assert result.reason == ""
    assert result.as_of == AS_OF
    assert result.request is not None
    assert result.request.snapshot_sha256 == _request().snapshot_sha256
    assert result.request.payload == THESIS_PAYLOAD


def test_receive_never_builds_its_own_trust_anchor() -> None:
    """``trusted`` is the caller's pin; the bundle's own signer is not one."""

    identity = _identity()
    signed = sign_bundle(_request(), identity)

    untrusted = receive_bundle(signed.to_dict(), {}, now=REQUESTED_AT)
    assert untrusted.status == "unknown_signer"
    assert untrusted.accepted is False

    foreign = Identity.from_seed(bytes(range(1, 33)))
    other = receive_bundle(signed.to_dict(), _trusted(foreign), now=REQUESTED_AT)
    assert other.status == "unknown_signer"



def test_receive_reports_each_refusal_with_its_existing_code() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    payload = dict(signed.payload)

    malformed = receive_bundle(
        _resign({**payload, "kind": "wire-transfer"}, identity),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert malformed.status == "malformed"

    flipped = bytearray(base64.b64decode(signed.signature))
    flipped[0] ^= 0x01
    invalid = SignedBundle(
        payload=signed.payload,
        signer=signed.signer,
        signature=base64.b64encode(bytes(flipped)).decode("ascii"),
    )
    assert (
        receive_bundle(invalid, _trusted(identity), now=REQUESTED_AT).status
        == "invalid_signature"
    )

    mismatch = receive_bundle(
        _resign({**payload, "snapshot_sha256": "0" * 64}, identity),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert mismatch.status == "snapshot_mismatch"

    assert (
        receive_bundle(
            signed.to_dict(),
            _trusted(Identity.from_seed(bytes(range(1, 33)))),
            now=REQUESTED_AT,
        ).status
        == "unknown_signer"
    )

    expired = receive_bundle(
        signed.to_dict(), _trusted(identity), now=REQUESTED_AT + timedelta(days=2)
    )
    assert expired.status == "expired"
    assert expired.accepted is False


def test_receive_reports_revoked_and_keeps_other_outcomes() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    trusted = _trusted(identity)
    fingerprint = identity.fingerprint()
    revoked = [fingerprint]

    denied = receive_bundle(
        signed.to_dict(), trusted, now=REQUESTED_AT, revoked_fingerprints=revoked
    )
    assert denied.status == "revoked" and denied.accepted is False
    assert fingerprint in denied.reason
    assert identity.public_key_b64() not in denied.reason
    assert receive_bundle(signed.to_dict(), trusted, now=REQUESTED_AT).status == "valid"
    assert (
        receive_bundle(signed.to_dict(), trusted, now=REQUESTED_AT, revoked_fingerprints=[])
        .status
        == "valid"
    )
    assert (
        receive_bundle(
            signed.to_dict(), trusted, now=REQUESTED_AT, revoked_fingerprints=["0" * 16]
        ).status
        == "valid"
    )

    invalid = SignedBundle(
        payload=signed.payload,
        signer=signed.signer,
        signature=base64.b64encode(b"\x00" * 64).decode("ascii"),
    )
    assert (
        receive_bundle(
            invalid, trusted, now=REQUESTED_AT, revoked_fingerprints=revoked
        ).status
        == "invalid_signature"
    )
    foreign = _trusted(Identity.from_seed(bytes(range(1, 33))))
    assert (
        receive_bundle(
            signed.to_dict(), foreign, now=REQUESTED_AT, revoked_fingerprints=revoked
        ).status
        == "unknown_signer"
    )
    late = REQUESTED_AT + timedelta(days=2)
    assert receive_bundle(signed.to_dict(), trusted, now=late).status == "expired"
    assert (
        receive_bundle(
            signed.to_dict(), trusted, now=late, revoked_fingerprints=revoked
        ).status
        == "revoked"
    )
    malformed = _resign({**signed.payload, "kind": "wire-transfer"}, identity)
    assert (
        receive_bundle(
            malformed, trusted, now=REQUESTED_AT, revoked_fingerprints=revoked
        ).status
        == "malformed"
    )


def test_receive_refuses_an_unparseable_envelope_instead_of_raising() -> None:
    identity = _identity()
    for broken in ({}, {"algorithm": "ed25519"}, {"payload": []}):
        result = receive_bundle(broken, _trusted(identity), now=REQUESTED_AT)
        assert result.status == "malformed"
        assert result.accepted is False


def test_receive_keeps_the_sender_invariants() -> None:
    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    for name, broken in (
        ("as_of", {**payload, "as_of": "2026-01-15T00:00:01Z"}),
        ("expires_at", {**payload, "expires_at": AS_OF}),
    ):
        result = receive_bundle(
            _resign(broken, identity), _trusted(identity), now=REQUESTED_AT
        )
        assert result.status == "malformed", name
        assert result.reason, name


def test_receive_requires_an_aware_now() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    with pytest.raises(ValueError, match="timezone-aware"):
        receive_bundle(signed.to_dict(), _trusted(identity), now=datetime(2026, 1, 15))


def test_receive_refuses_a_non_object_envelope_instead_of_raising() -> None:
    """JSON ``null``/``[]``/a string parses, but is not a signed bundle."""

    identity = _identity()
    for broken in (None, [], "{}", 3, True):
        result = receive_bundle(broken, _trusted(identity), now=REQUESTED_AT)  # type: ignore[arg-type]
        assert result.status == "malformed"
        assert result.accepted is False


class _ShiftingMapping(dict):
    """A ``dict`` subclass that changes ``payload`` after the first read."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.reads = 0

    def __getitem__(self, key: str) -> object:
        if key == "payload":
            self.reads += 1
            if self.reads > 1:
                payload = dict(dict.__getitem__(self, "payload"))
                payload["as_of"] = "2026-01-02T00:00:00Z"
                return payload
        return dict.__getitem__(self, key)


def test_receive_reads_the_caller_mapping_once() -> None:
    """JR3 R2: the payload used must be the one the signature covered."""

    identity = _identity()
    signed = sign_bundle(_request(), identity)
    shifting = _ShiftingMapping(signed.to_dict())

    result = receive_bundle(shifting, _trusted(identity), now=REQUESTED_AT)

    assert shifting.reads == 1
    assert result.status == "valid"
    assert result.as_of == AS_OF


SIGNED_AS_OF = "2026-01-01T00:00:00Z"
SHIFTED_AS_OF = "2026-01-02T00:00:00Z"


def _request_with_signed_as_of() -> BundleRequest:
    """``_request()`` with ``as_of`` on 2026-01-01, before ``requested_at``."""

    base = _request()
    return BundleRequest(
        id=base.id,
        kind=base.kind,
        subject_id=base.subject_id,
        as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        payload=dict(THESIS_PAYLOAD),
        requested_at=base.requested_at,
        requested_by=base.requested_by,
        expires_at=base.expires_at,
        nonce=base.nonce,
    )


class _ShiftingPayload(dict):
    """A payload that answers ``as_of`` honestly for N reads, then lies.

    The shift lands in the subclass's own storage, not only in its overridden
    accessors, so anything that copies the payload after verification inherits
    the lie: ``dict(snapshot)`` copies the underlying storage on CPython's fast
    path and never calls ``__getitem__``/``get``. A ``dict()``-copy body
    therefore cannot pass this fixture.

    Calibration (JR3, verdict ``6156058933``): ``verify_bundle`` reads ``as_of``
    four times (twice in the field-type loop, once in
    ``BundleRequest.model_validate``, once in the timestamp-parse loop); the
    fifth read is the post-verification re-validation in the parked body. With
    ``flip_after = 3`` the verified ``BundleRequest`` carries ``2026-01-01`` and
    every later read sees ``2026-01-02``. Both ``__getitem__`` and ``get`` count.
    """

    def __init__(self, payload: dict, *, flip_after: int) -> None:
        super().__init__(payload)
        self.flip_after = flip_after
        self.reads = 0

    def _as_of(self) -> str:
        self.reads += 1
        if self.reads <= self.flip_after:
            return SIGNED_AS_OF
        dict.__setitem__(self, "as_of", SHIFTED_AS_OF)
        return SHIFTED_AS_OF

    def __getitem__(self, key: str) -> object:
        if key == "as_of":
            return self._as_of()
        return dict.__getitem__(self, key)

    def get(self, key: str, default: object = None) -> object:
        if key == "as_of":
            return self._as_of()
        return dict.get(self, key, default)


def test_receive_uses_the_request_verified_by_the_signature_check() -> None:
    """JR3 R3: ``receive_bundle`` must not re-read the caller's payload.

    A ``dict`` subclass answers ``as_of`` genuinely while the verifier looks at
    it (``2026-01-01T00:00:00Z``, the signed instant) and with a different, also
    valid instant (``2026-01-02T00:00:00Z``) on the post-verification read. The
    accepted result must carry the instant the signature actually covered, so
    it has to be built from the ``BundleRequest`` the verifier already built.
    The lie is written into the payload's storage as well, so a ``dict()`` copy
    taken after verification sees ``2026-01-02`` and fails the assertion: the
    test rejects the copy shortcut, not just the literal re-read.
    """

    identity = _identity()
    signed = sign_bundle(_request_with_signed_as_of(), identity)
    assert signed.payload["as_of"] == SIGNED_AS_OF

    envelope = signed.to_dict()
    payload = _ShiftingPayload(envelope["payload"], flip_after=3)
    envelope["payload"] = payload

    result = receive_bundle(envelope, _trusted(identity), now=REQUESTED_AT)

    assert result.status == "valid"
    assert result.accepted is True
    assert result.as_of == SIGNED_AS_OF
    assert result.request is not None
    assert result.request.signed_view()["as_of"] == SIGNED_AS_OF
    # The fix consumes the verified request: verification's four reads are all,
    # and the parked head's fifth read (the one that returned the lie) is gone.
    assert payload.reads == 4

    # Control: with the shift active from the very first read the same call must
    # be refused, which proves the subclass really moves the value and the
    # assertion above is not vacuous. On the parked head the refusal surfaces as
    # ``malformed`` (the canonical-form check); ``canonical_bytes`` serialises
    # the real dict items, so only the later field reads shift.
    control_envelope = signed.to_dict()
    control_envelope["payload"] = _ShiftingPayload(
        control_envelope["payload"], flip_after=0
    )
    control = receive_bundle(control_envelope, _trusted(identity), now=REQUESTED_AT)
    assert control.accepted is False
    assert control.status != "valid"


PRE_VERIFICATION_SIGNED_AS_OF = "2026-01-02T00:00:00Z"
PRE_VERIFICATION_STORED_AS_OF = "2026-01-01T00:00:00Z"


def _request_with_as_of(as_of: str) -> BundleRequest:
    """``_request()`` with the given canonical ``Z``-suffixed ``as_of``."""

    moment = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    base = _request()
    return BundleRequest(
        id=base.id,
        kind=base.kind,
        subject_id=base.subject_id,
        as_of=moment,
        payload=dict(THESIS_PAYLOAD),
        requested_at=base.requested_at,
        requested_by=base.requested_by,
        expires_at=base.expires_at,
        nonce=base.nonce,
    )


class _ItemsLyingPayload(dict):
    """A payload that answers the signed instant on every read, stores another.

    ``canonical_bytes`` walks ``items()`` and the verifier reads through
    ``__getitem__``/``get``, so the signature covers
    ``2026-01-02T00:00:00Z``. A ``dict(snapshot)`` copy goes through CPython's
    fast path and copies the underlying storage instead, which holds
    ``2026-01-01T00:00:00Z``: that is the value a copy taken before
    verification would carry into the accepted request.
    """

    def __init__(self, payload: dict, *, signed_as_of: str, stored_as_of: str) -> None:
        super().__init__({**payload, "as_of": stored_as_of})
        self.signed_as_of = signed_as_of

    def _answer(self, key: str, value: object) -> object:
        return self.signed_as_of if key == "as_of" else value

    def items(self):  # type: ignore[override]
        for key, value in dict.items(self):
            yield key, self._answer(key, value)

    def __getitem__(self, key: str) -> object:
        return self._answer(key, dict.__getitem__(self, key))

    def get(self, key: str, default: object = None) -> object:
        if key in self:
            return self._answer(key, dict.__getitem__(self, key))
        return default


def test_receive_builds_from_the_verified_payload_not_a_pre_verification_copy() -> None:
    """#346: a copy taken before verification must not decide what was accepted.

    The payload stores ``2026-01-01T00:00:00Z`` but every read — the canonical
    bytes the signature covers, and the verifier's field reads — answers
    ``2026-01-02T00:00:00Z``. A receive path that snapshots the payload before
    calling ``verify_bundle`` and builds the request from that snapshot accepts
    the bundle as ``2026-01-01T00:00:00Z``; the test fails on it.
    """

    identity = _identity()
    signed = sign_bundle(_request_with_as_of(PRE_VERIFICATION_SIGNED_AS_OF), identity)
    assert signed.payload["as_of"] == PRE_VERIFICATION_SIGNED_AS_OF

    envelope = signed.to_dict()
    payload = _ItemsLyingPayload(
        envelope["payload"],
        signed_as_of=PRE_VERIFICATION_SIGNED_AS_OF,
        stored_as_of=PRE_VERIFICATION_STORED_AS_OF,
    )
    envelope["payload"] = payload

    result = receive_bundle(envelope, _trusted(identity), now=REQUESTED_AT)

    assert result.status == "valid"
    assert result.accepted is True
    assert result.as_of == PRE_VERIFICATION_SIGNED_AS_OF
    assert result.request is not None
    assert result.request.signed_view()["as_of"] == PRE_VERIFICATION_SIGNED_AS_OF

    # Control: reads answer the signed instant while a pre-verification copy
    # carries the stored one. The assertions above are only load-bearing while
    # these differ, which is what pins the verify-then-build ordering.
    assert payload["as_of"] == PRE_VERIFICATION_SIGNED_AS_OF
    snapshot = dict(payload)
    assert snapshot["as_of"] == PRE_VERIFICATION_STORED_AS_OF
    assert snapshot["as_of"] != result.as_of
