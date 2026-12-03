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
        "id": "0123456789abcdef0123456789abcdef",
        "kind": "thesis",
        "subject_id": "th-001",
        "as_of": datetime(2026, 1, 15, tzinfo=timezone.utc),
        "payload": dict(THESIS_PAYLOAD),
        "requested_at": REQUESTED_AT,
        "requested_by": "alice",
        "expires_at": datetime(2026, 1, 16, tzinfo=timezone.utc),
        "nonce": "fedcba9876543210fedcba9876543210",
    }
    fields.update(overrides)
    return BundleRequest(**fields)  # type: ignore[arg-type]


def _identity() -> Identity:
    return Identity.from_seed(bytes(range(32)))


def _trusted(identity: Identity) -> dict[str, bytes]:
    return {identity.fingerprint(): identity.public_key_bytes()}


@pytest.mark.parametrize("field", ["id", "nonce"])
@pytest.mark.parametrize(
    "value",
    ["../../notes", "req-1", "0" * 31, "0" * 33, "A" * 32, "0" * 31 + "/"],
)
def test_identifiers_are_constrained_to_the_uuid4_hex_form(field: str, value: str) -> None:
    """``id`` and ``nonce`` are path and log components, so the model pins them.

    ``0``*31 and ``A``*32 pin the length and the case; ``0``*31+``/`` pins that a
    separator cannot arrive even at the right length.
    """

    with pytest.raises(ValidationError):
        _request(**{field: value})

    accepted = _request(**{field: "0123456789abcdef0123456789abcdef"})
    assert getattr(accepted, field) == "0123456789abcdef0123456789abcdef"


def test_a_sub_second_expires_at_that_collapses_onto_requested_at_is_rejected() -> None:
    """JR3 R2: the whole-second normalisation is a validator, not just rendering.

    ``expires_at`` is later than ``requested_at`` in real time but renders as the
    same whole second, so the document the sender would sign has
    ``expires_at == requested_at`` and every receiver must refuse it. Catching it
    at construction keeps that impossible document from being built at all.
    """

    with pytest.raises(ValidationError, match="expires_at must be after requested_at"):
        _request(
            requested_at=datetime(2026, 1, 15, 0, 0, 0, 100000, tzinfo=timezone.utc),
            expires_at=datetime(2026, 1, 15, 0, 0, 0, 900000, tzinfo=timezone.utc),
        )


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
    # The trust anchor is the fingerprint: carrying the right raw key under a
    # label the receiver did not pin is *not* a trusted signer (#22).
    labelled = {"any-label": identity.public_key_b64()}
    assert verify_bundle(signed, labelled, now=REQUESTED_AT).status == "unknown_signer"
    wrong_key = {identity.fingerprint(): Identity.from_seed(bytes(range(1, 33))).public_key_bytes()}
    assert (
        verify_bundle(signed, wrong_key, now=REQUESTED_AT).status == "invalid_signature"
    )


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


def test_expiry_instant_expires_and_one_second_earlier_is_valid() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    expires_at = _request().expires_at
    assert expires_at is not None
    assert verify_bundle(signed, _trusted(identity), now=expires_at - timedelta(seconds=1)).valid
    at_expiry = verify_bundle(signed, _trusted(identity), now=expires_at)
    assert at_expiry.status == "expired"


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


def _resign(payload: dict, identity: Identity) -> SignedBundle:
    """Sign an arbitrary payload with the real key (attacker-writable document)."""

    return SignedBundle(
        payload=payload,
        signer={
            "algorithm": "ed25519",
            "public_key": identity.public_key_b64(),
            "fingerprint": identity.fingerprint(),
        },
        signature=base64.b64encode(identity.sign(canonical_bytes(payload))).decode("ascii"),
    )


def test_carried_fingerprint_must_be_derived_from_the_public_key() -> None:
    from janus.share.keys import FINGERPRINT_HEX_LENGTH

    identity = _identity()
    signed = sign_bundle(_request(), identity)
    foreign = Identity.from_seed(bytes(range(1, 33)))
    # A signature that is correct for this key, carried next to someone else's
    # fingerprint: the eye-comparison field would otherwise be attacker-chosen.
    forged = {**signed.signer, "fingerprint": foreign.fingerprint()}
    verdict = verify_bundle(
        SignedBundle(signed.payload, forged, signed.signature),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert verdict.status == "malformed"
    assert "fingerprint" in verdict.reason
    # The old encoding bug (base64 of the fingerprint bytes) and short/non-hex
    # values are refused by the same check, never silently ignored.
    for bad in (
        base64.b64encode(hashlib.sha256(identity.public_key_bytes()).digest()).decode("ascii"),
        "0" * FINGERPRINT_HEX_LENGTH,
        "ABCDEF0123456789",
        "abc",
        "not-hex-at-all!!",
    ):
        broken = {**signed.signer, "fingerprint": bad}
        assert (
            verify_bundle(
                SignedBundle(signed.payload, broken, signed.signature),
                _trusted(identity),
                now=REQUESTED_AT,
            ).status
            == "malformed"
        )


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), "\ud800", object()],
    ids=["nan", "inf", "lone-surrogate", "not-json"],
)
def test_unserialisable_payload_is_malformed_not_an_exception(bad_value: object) -> None:
    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    payload["payload"] = {**payload["payload"], "note": bad_value}
    # The signature is irrelevant: canonicalising the payload raises before it
    # can be checked, and the verifier must turn that into a verdict.
    document = SignedBundle(
        payload=payload,
        signer={
            "algorithm": "ed25519",
            "public_key": identity.public_key_b64(),
            "fingerprint": identity.fingerprint(),
        },
        signature=base64.b64encode(b"\x00" * 64).decode("ascii"),
    )
    verdict = verify_bundle(document, _trusted(identity), now=REQUESTED_AT)
    assert verdict.status == "malformed"
    assert "canonical" in verdict.reason


def test_non_iso_timestamps_in_the_signed_view_are_malformed() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    for name in ("as_of", "requested_at", "issued_at", "expires_at"):
        payload = dict(signed.payload)
        payload[name] = "not-a-timestamp"
        verdict = verify_bundle(
            _resign(payload, identity), _trusted(identity), now=REQUESTED_AT
        )
        assert verdict.status == "malformed"
        assert name in verdict.reason


def test_malformed_trusted_map_is_a_verdict_not_an_exception() -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    assert verify_bundle(signed, {"label": "not-base64!"}, now=REQUESTED_AT).status == (
        "malformed"
    )
    short = verify_bundle(signed, {"label": b"short"}, now=REQUESTED_AT)
    assert short.status == "unknown_signer"


def test_a_trusted_signer_cannot_send_a_request_the_sender_would_refuse() -> None:
    """The receiving side holds the sender to the sender's own invariants.

    ``bundle.py:109-112`` refuses these documents when they are built. A valid
    signature only proves who wrote the document, not that this install would
    have sent it, so ``verify_bundle`` must refuse them as well instead of
    saying ``valid`` to a hand-signed bundle with an unknown kind or a future
    ``as_of``.
    """

    identity = _identity()
    base = dict(sign_bundle(_request(), identity).payload)
    cases = {
        "unknown-kind": {**base, "kind": "wire-transfer"},
        "as-of-after-requested-at": {**base, "as_of": "2026-01-15T00:00:01Z"},
        "expires-at-requested-at": {**base, "expires_at": "2026-01-15T00:00:00Z"},
        "expires-before-requested-at": {**base, "expires_at": "2026-01-14T00:00:00Z"},
    }
    for name, payload in cases.items():
        # The real key hand-signs the payload, so the signature is valid and only
        # the invariants can refuse the document.
        verdict = verify_bundle(_resign(payload, identity), _trusted(identity), now=REQUESTED_AT)
        assert verdict.status == "malformed", name
        assert "share request" in verdict.reason, name
        # The same document cannot be built on the sending side either.
        with pytest.raises(ValidationError):
            BundleRequest.model_validate(payload)


def test_a_payload_that_does_not_round_trip_to_the_signed_bytes_is_malformed() -> None:
    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    # Same instant as the pinned request, different bytes: a receiver that
    # re-renders the document would be looking at something the signer did not
    # write, so the round-trip check refuses it rather than normalising silently.
    payload["as_of"] = "2026-01-15T01:00:00+01:00"
    verdict = verify_bundle(_resign(payload, identity), _trusted(identity), now=REQUESTED_AT)
    assert verdict.status == "malformed"
    assert "as_of" in verdict.reason
    assert "canonical" in verdict.reason


def test_as_of_at_the_calendar_start_is_malformed_not_an_overflow_error() -> None:
    """A hand-signed as_of whose UTC normalisation overflows must not escape."""

    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    verdict = verify_bundle(
        _resign({**payload, "as_of": "0001-01-01T00:00:00+14:00"}, identity),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert verdict.status == "malformed"
    assert "as_of" in verdict.reason


def test_expires_at_at_the_calendar_end_is_malformed_not_an_overflow_error() -> None:
    """A hand-signed expires_at whose UTC normalisation overflows must not escape."""

    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    verdict = verify_bundle(
        _resign({**payload, "expires_at": "9999-12-31T23:59:59-14:00"}, identity),
        _trusted(identity),
        now=REQUESTED_AT,
    )
    assert verdict.status == "malformed"
    assert "expires_at" in verdict.reason


def test_a_non_canonical_timestamp_names_the_offending_field() -> None:
    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    for name, value in (
        ("as_of", "2026-01-15T00:00:00.000Z"),
        ("issued_at", "2026-01-15T01:00:00+01:00"),
    ):
        verdict = verify_bundle(
            _resign({**payload, name: value}, identity),
            _trusted(identity),
            now=REQUESTED_AT,
        )
        assert verdict.status == "malformed", name
        assert name in verdict.reason, name
        assert "canonical" in verdict.reason, name


def test_a_microsecond_instant_is_truncated_to_whole_seconds() -> None:
    """The sender's own default carries microseconds; the wire form does not."""

    request = BundleRequest.new(
        kind="thesis",
        subject_id="th-001",
        as_of=datetime(2026, 1, 14, 23, 59, 59, 500000, tzinfo=timezone.utc),
        payload=dict(THESIS_PAYLOAD),
        requested_by="alice",
        requested_at=datetime(2026, 1, 15, 0, 0, 0, 382221, tzinfo=timezone.utc),
    )
    view = request.signed_view()
    assert view["requested_at"] == "2026-01-15T00:00:00Z"
    assert view["as_of"] == "2026-01-14T23:59:59Z"

    verdict = verify_bundle(sign_bundle(request, _identity()), _trusted(_identity()),
                            now=REQUESTED_AT)
    assert verdict.status == "valid"


def test_a_fractional_second_timestamp_is_malformed_and_names_the_field() -> None:
    """The contract says whole seconds; a document that spells a fraction out is refused."""

    identity = _identity()
    payload = dict(sign_bundle(_request(), identity).payload)
    for name, value in (
        ("requested_at", "2026-01-15T00:00:00.382221Z"),
        ("as_of", "2026-01-15T00:00:00.000Z"),
    ):
        verdict = verify_bundle(
            _resign({**payload, name: value}, identity),
            _trusted(identity),
            now=REQUESTED_AT,
        )
        assert verdict.status == "malformed", name
        assert name in verdict.reason, name
        assert "canonical" in verdict.reason, name
