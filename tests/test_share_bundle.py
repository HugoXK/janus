from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from janus.share.bundle import (
    APPROVAL_WINDOW,
    SIGNED_FIELDS,
    SPEC_VERSION,
    BundleRequest,
    canonical_bytes,
)
from janus.share.keys import Identity
from janus.share.signing import SignedBundle, sign_bundle, verify_bundle

THESIS_PAYLOAD = {
    "thesis_id": "th-001",
    "as_of": "2026-01-15T00:00:00Z",
    "horizon_days": 30,
    "direction": "long",
    "rationale": "LNG contract backlog",
    "confidence": 0.62,
}
CANONICAL_PAYLOAD = (
    b'{"as_of":"2026-01-15T00:00:00Z","confidence":0.62,"direction":"long",'
    b'"horizon_days":30,"rationale":"LNG contract backlog","thesis_id":"th-001"}'
)
SNAPSHOT_SHA256 = "50969036ff3d369f514f1cb24cc0e97a415dd28862e0d5c752a073e340060c7c"
REQUESTED_AT = datetime(2026, 1, 15, tzinfo=timezone.utc)


def _request(**overrides: object) -> BundleRequest:
    fields: dict[str, object] = {
        "id": "req-1",
        "kind": "thesis",
        "subject_id": "th-001",
        "as_of": datetime(2026, 1, 15, tzinfo=timezone.utc),
        "payload": dict(THESIS_PAYLOAD),
        "requested_at": REQUESTED_AT,
        "requested_by": "alice",
        "expires_at": datetime(2026, 1, 16, tzinfo=timezone.utc),
        "nonce": "nonce-1",
    }
    fields.update(overrides)
    return BundleRequest(**fields)  # type: ignore[arg-type]


def _identity() -> Identity:
    return Identity.from_seed(bytes(range(32)))


def _trusted(identity: Identity) -> dict[str, bytes]:
    return {identity.fingerprint(): identity.public_key_bytes()}


def test_issue_22_fixture_bytes_and_snapshot_are_pinned() -> None:
    assert canonical_bytes(THESIS_PAYLOAD) == CANONICAL_PAYLOAD
    request = _request()
    assert request.snapshot_sha256 == SNAPSHOT_SHA256
    assert request.snapshot_sha256 == hashlib.sha256(CANONICAL_PAYLOAD).hexdigest()
    view = request.signed_view()
    assert set(view) == set(SIGNED_FIELDS)
    assert view["spec_version"] == SPEC_VERSION
    assert request.bundle_payload() == view == request.signed_view()
    assert request.signed_bytes() == canonical_bytes(view)


def test_insertion_order_and_non_ascii_do_not_change_the_snapshot() -> None:
    reordered = dict(reversed(list(THESIS_PAYLOAD.items())))
    assert canonical_bytes(reordered) == CANONICAL_PAYLOAD
    unicode_payload = {"rationale": "LNG backlog — 液化天然气", "thesis_id": "th-001"}
    assert "—" in canonical_bytes(unicode_payload).decode("utf-8")


def test_new_gives_a_twenty_four_hour_approval_window_and_derived_defaults() -> None:
    request = BundleRequest.new(
        kind="forecast",
        subject_id="ACME",
        as_of="2026-01-15T00:00:00Z",
        payload={"forecast_id": "f-1"},
        requested_by="alice",
        requested_at="2026-01-15T00:00:00Z",
    )
    assert request.expires_at == request.requested_at + APPROVAL_WINDOW
    assert request.expires_at == datetime(2026, 1, 16, tzinfo=timezone.utc)
    assert request.issued_at == request.requested_at
    assert len(request.id) == 32 and len(request.nonce) == 32


def test_request_validation_names_the_field() -> None:
    with pytest.raises(ValidationError, match="id must not be empty"):
        _request(id=" ")
    with pytest.raises(ValidationError, match="kind must be one of"):
        _request(kind="trade")
    with pytest.raises(ValidationError, match="as_of must not be after requested_at"):
        _request(as_of=REQUESTED_AT + timedelta(seconds=1))
    with pytest.raises(ValidationError, match="expires_at must be after requested_at"):
        _request(expires_at=REQUESTED_AT)
    with pytest.raises(ValidationError, match="snapshot_sha256 does not match"):
        _request(snapshot_sha256="0" * 64)
    with pytest.raises(ValidationError, match="Out of range float values are not JSON compliant"):
        _request(payload={"a": float("nan")})
    with pytest.raises(ValidationError, match="as_of must be timezone-aware"):
        _request(as_of=datetime(2026, 1, 15))


def test_sign_and_verify_round_trip() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    assert signed.algorithm == "ed25519"
    assert signed.signer["public_key"] == identity.public_key_b64()
    assert signed.signer["fingerprint"] == identity.fingerprint()
    assert verify_bundle(signed, _trusted(identity), now=REQUESTED_AT).valid
    assert verify_bundle(signed.to_dict(), _trusted(identity), now=REQUESTED_AT).valid
    labelled = {"any-label": identity.public_key_b64()}
    assert verify_bundle(signed, labelled, now=REQUESTED_AT).valid


def test_flipped_payload_byte_is_invalid_signature() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    payload = dict(signed.payload)
    payload["payload"] = {**payload["payload"], "rationale": "LNG contract backlog "}
    verdict = verify_bundle(
        SignedBundle(payload=payload, signer=signed.signer, signature=signed.signature),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert verdict.status == "invalid_signature"
    edited_digest = dict(signed.payload)
    edited_digest["snapshot_sha256"] = "f" * 64
    second = verify_bundle(
        SignedBundle(
            payload=edited_digest, signer=signed.signer, signature=signed.signature
        ),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert not second.valid


def test_flipped_signature_byte_is_invalid_signature() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    raw = bytearray(base64.b64decode(signed.signature))
    raw[-1] ^= 0xFF
    broken = SignedBundle(
        payload=signed.payload,
        signer=signed.signer,
        signature=base64.b64encode(bytes(raw)).decode("ascii"),
    )
    assert verify_bundle(broken, _trusted(identity), now=REQUESTED_AT).status == (
        "invalid_signature"
    )


def test_empty_or_foreign_trusted_set_is_unknown_signer() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    other = Identity.from_seed(bytes(range(1, 33)))
    assert verify_bundle(signed, {}, now=REQUESTED_AT).status == "unknown_signer"
    verdict = verify_bundle(signed, _trusted(other), now=REQUESTED_AT + timedelta(days=30))
    assert verdict.status == "unknown_signer"


def test_expiry_boundary_is_inclusive_and_one_second_late_expires() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    expires_at = _request().expires_at
    assert expires_at is not None
    assert verify_bundle(signed, _trusted(identity), now=expires_at).valid
    late = verify_bundle(signed, _trusted(identity), now=expires_at + timedelta(seconds=1))
    assert late.status == "expired"


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda payload: payload.pop("nonce"), "payload must carry exactly the bundle fields"),
        (lambda payload: payload.update(spec_version="janus-share/2"), "unsupported spec_version"),
        (lambda payload: payload.update(payload=[1, 2]), "payload.payload must be an object"),
    ],
)
def test_malformed_payloads_are_named(mutate, reason: str) -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    payload = dict(signed.payload)
    mutate(payload)
    verdict = verify_bundle(
        SignedBundle(payload=payload, signer=signed.signer, signature=signed.signature),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert verdict.status == "malformed"
    assert reason in verdict.reason


def test_malformed_envelopes_are_named() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    envelope = signed.to_dict()
    signer = envelope["signer"]
    assert isinstance(signer, dict)
    cases = [
        ({"payload": envelope["payload"]}, "signed bundle must carry"),
        ({**envelope, "algorithm": "rsa"}, "unsupported algorithm"),
        ({**envelope, "signature": "not base64!"}, "not base64"),
        (
            {
                **envelope,
                "signer": {"algorithm": "ed25519", "public_key": "AAAA", "fingerprint": "AAAA"},
            },
            "public_key must be 32 bytes",
        ),
        (
            {**envelope, "signer": {"algorithm": "ed25519", "public_key": signer["public_key"]}},
            "signer must carry algorithm, public_key, fingerprint",
        ),
    ]
    for broken, reason in cases:
        verdict = verify_bundle(broken, _trusted(identity), now=REQUESTED_AT)
        assert verdict.status == "malformed"
        assert reason in verdict.reason
