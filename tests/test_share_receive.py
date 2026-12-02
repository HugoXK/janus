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
        id="req-1",
        kind="thesis",
        subject_id="th-001",
        as_of=REQUESTED_AT,
        payload=dict(THESIS_PAYLOAD),
        requested_at=REQUESTED_AT,
        requested_by="alice",
        expires_at=REQUESTED_AT + timedelta(days=1),
        nonce="nonce-1",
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
