from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .bundle import (
    APPROVAL_WINDOW,
    NONCE_PATTERN,
    SIGNED_FIELDS,
    SPEC_VERSION,
    BundleRequest,
    canonical_bytes as canonical_bundle_bytes,
)
from .keys import FINGERPRINT_HEX_LENGTH, PUBLIC_KEY_BYTES

SIGNATURE_ALGORITHM = "hmac-sha256"
SHARE_VERSION = "share-v1"

#: Every member an HMAC envelope's signed body must carry. The two names after
#: ``identity`` are #460's: without them the same file verified as valid
#: forever, on every machine, because nothing bounded or consumed it.
ENVELOPE_FIELDS: tuple[str, ...] = (
    "version",
    "kind",
    "request_id",
    "as_of",
    "snapshot_hash",
    "payload_hash",
    "payload",
    "approval",
    "identity",
    "nonce",
    "expires_at",
    "signature",
)


class ShareVerificationError(ValueError):
    """Raised when a share envelope is malformed or unverifiable."""


def canonical_json(payload: Any) -> str:
    # ``allow_nan=False`` keeps the signed bytes valid RFC-8259 JSON: a NaN or
    # Infinity payload raises instead of producing an envelope no other JSON
    # implementation can read.
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        allow_nan=False,
    )


def payload_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _parse_time(value: datetime | str, *, name: str = "as_of") -> datetime:
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(
        str(value).replace("Z", "+00:00")
    )
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise ValueError(f"{name} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _revoked_key_id_set(revoked_key_ids: Any) -> frozenset[str]:
    """Validate the caller-supplied revocation set for the HMAC path (#934).

    ``None`` means no revocation input. A collection of non-empty strings is
    accepted; a bare string or any empty/non-string element is refused rather
    than guessed at.
    """

    if revoked_key_ids is None:
        return frozenset()
    if isinstance(revoked_key_ids, (str, bytes)):
        raise ValueError("revoked_key_ids must be a collection of key ids")
    try:
        values = list(revoked_key_ids)
    except TypeError as exc:
        raise ValueError("revoked_key_ids must be a collection of key ids") from exc
    for value in values:
        if not isinstance(value, str) or not value:
            raise ValueError("revoked_key_ids must contain only non-empty strings")
    return frozenset(values)


def _revoked_fingerprint_set(revoked_fingerprints: Any) -> frozenset[str]:
    """Validate the caller-supplied revoked signer fingerprints for bundles (#931).

    ``None`` means no revocation input. Each element must be a canonical
    fingerprint: exactly ``FINGERPRINT_HEX_LENGTH`` lowercase hex characters, the
    form :meth:`Identity.fingerprint` emits. A bare string or a malformed or
    non-string element is refused rather than guessed at.
    """

    if revoked_fingerprints is None:
        return frozenset()
    if isinstance(revoked_fingerprints, (str, bytes)):
        raise ValueError("revoked_fingerprints must be a collection of signer fingerprints")
    try:
        values = list(revoked_fingerprints)
    except TypeError as exc:
        raise ValueError("revoked_fingerprints must be a collection of signer fingerprints") from exc
    for value in values:
        if (
            not isinstance(value, str)
            or len(value) != FINGERPRINT_HEX_LENGTH
            or any(char not in "0123456789abcdef" for char in value)
        ):
            raise ValueError(
                "revoked_fingerprints must contain only "
                f"{FINGERPRINT_HEX_LENGTH}-character lowercase hex fingerprints"
            )
    return frozenset(values)


class ShareSigner:
    """Sign a share envelope with the local bot-social identity.

    This baseline uses HMAC-SHA256 so the core has no cryptography dependency.
    The secret never enters the envelope or logs. For cross-party sharing,
    swap this for an asymmetric signer while keeping the same envelope shape.
    """

    def __init__(self, secret: str | bytes, *, key_id: str = "local") -> None:
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if not secret:
            raise ValueError("share signing secret must not be empty")
        if not key_id:
            raise ValueError("key_id must not be empty")
        self._secret = secret
        self.key_id = key_id

    def build_envelope(
        self,
        *,
        kind: str,
        payload: Any,
        as_of: datetime | str,
        snapshot_hash: str,
        request_id: str,
        approved_by: str,
        approved_at: datetime | str,
        nonce: str | None = None,
        expires_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        if not kind:
            raise ValueError("kind must not be empty")
        if not snapshot_hash:
            raise ValueError("snapshot_hash must not be empty")
        if not request_id:
            raise ValueError("request_id must not be empty")
        if not approved_by:
            raise ValueError("approved_by must not be empty")
        approved_stamp = _parse_time(approved_at, name="approved_at")
        expires_stamp = (
            approved_stamp + APPROVAL_WINDOW
            if expires_at is None
            else _parse_time(expires_at, name="expires_at")
        )
        if expires_stamp <= approved_stamp:
            raise ValueError("expires_at must be after approved_at")
        # ``nonce`` is minted here and signed with everything else, so a
        # re-sent envelope is byte-identical to the one already consumed and
        # the acceptance store can name it.
        nonce_value = uuid4().hex if nonce is None else nonce
        if not isinstance(nonce_value, str) or not NONCE_PATTERN.fullmatch(nonce_value):
            raise ValueError("nonce must be 32 lowercase hex characters")
        body = {
            "version": SHARE_VERSION,
            "kind": str(kind),
            "request_id": str(request_id),
            "as_of": _parse_time(as_of).isoformat(),
            "snapshot_hash": str(snapshot_hash),
            "payload_hash": payload_hash(payload),
            "payload": payload,
            "approval": {
                "approved_by": str(approved_by),
                "approved_at": approved_stamp.isoformat(),
            },
            "identity": {
                "key_id": self.key_id,
                "algorithm": SIGNATURE_ALGORITHM,
            },
            "nonce": nonce_value,
            "expires_at": expires_stamp.isoformat(),
        }
        return {**body, "signature": self._sign(body)}

    def sign(self, body: dict[str, Any]) -> dict[str, Any]:
        if "signature" in body:
            raise ValueError("body already contains a signature")
        return {**body, "signature": self._sign(body)}

    def check(
        self,
        envelope: dict[str, Any],
        *,
        request_id: str,
        now: datetime | None = None,
        revoked_key_ids: Any = None,
    ) -> "Verdict":
        """One named status for one envelope, and nothing written.

        ``valid`` / ``expired`` / ``invalid_signature`` / ``malformed`` are the
        four outcomes the acceptance path reports (#460 AC2), plus ``revoked``
        when the caller's ``revoked_key_ids`` names this envelope's key (#934).
        The signature is checked before the clock, so an edited ``expires_at``
        reads ``invalid_signature`` and never ``expired``: a forged instant must
        not be able to claim the honesty of a merely stale one. Revocation is
        checked after the signature and payload hash and before the nonce or
        approval clock, so a forged envelope still reads ``invalid_signature``
        and a revoked+expired one reads ``revoked``.
        """

        revoked = _revoked_key_id_set(revoked_key_ids)
        if not isinstance(envelope, dict):
            return Verdict("malformed", "envelope must be a JSON object")
        for name in ENVELOPE_FIELDS:
            if name not in envelope:
                return Verdict("malformed", f"envelope is missing {name}")
        if envelope["version"] != SHARE_VERSION:
            return Verdict("malformed", f"unsupported version: {envelope['version']!r}")
        if not request_id or envelope["request_id"] != request_id:
            return Verdict(
                "invalid_signature",
                "envelope is bound to another request",
            )
        identity = envelope["identity"]
        if not isinstance(identity, dict):
            return Verdict("malformed", "identity must be an object")
        if identity.get("algorithm") != SIGNATURE_ALGORITHM:
            return Verdict(
                "malformed", f"unsupported algorithm: {identity.get('algorithm')!r}"
            )
        if identity.get("key_id") != self.key_id:
            return Verdict(
                "malformed",
                f"envelope was issued for key {identity.get('key_id')!r}, not {self.key_id!r}",
            )
        signature = envelope["signature"]
        if not isinstance(signature, str):
            return Verdict("malformed", "signature must be a string")
        body = {key: value for key, value in envelope.items() if key != "signature"}
        try:
            expected_signature = self._sign(body)
        except (TypeError, ValueError) as exc:
            # ``json.loads`` accepts ``NaN`` and ``Infinity``; the canonical
            # bytes refuse them, so an envelope that cannot be signed cannot be
            # a verdict of "invalid signature" either.
            return Verdict("malformed", f"envelope is not canonical JSON: {exc}")
        if not hmac.compare_digest(signature, expected_signature):
            return Verdict("invalid_signature", "signature does not match the envelope")
        try:
            expected_payload_hash = payload_hash(body.get("payload"))
        except (TypeError, ValueError) as exc:
            return Verdict("malformed", f"payload is not canonical JSON: {exc}")
        if body.get("payload_hash") != expected_payload_hash:
            return Verdict("invalid_signature", "payload_hash does not match the payload")
        if identity.get("key_id") in revoked:
            return Verdict("revoked", f"key_id {self.key_id} is revoked")
        nonce = envelope["nonce"]
        if not isinstance(nonce, str) or not NONCE_PATTERN.fullmatch(nonce):
            return Verdict("malformed", "nonce must be 32 lowercase hex characters")
        approval = envelope["approval"]
        if not isinstance(approval, dict) or "approved_at" not in approval:
            return Verdict("malformed", "approval must carry approved_at")
        try:
            approved_stamp = _parse_time(approval["approved_at"], name="approved_at")
            expires_stamp = _parse_time(envelope["expires_at"], name="expires_at")
        except (TypeError, ValueError) as exc:
            return Verdict("malformed", f"approval timestamps are unreadable: {exc}")
        if expires_stamp <= approved_stamp:
            return Verdict("malformed", "expires_at must be after approved_at")
        moment = now if now is not None else datetime.now(timezone.utc)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        # The expiry instant itself is already too late, the same rule
        # ``verify_bundle`` applies: sender and receiver must not disagree
        # about whether one instant is inside the window.
        if moment.astimezone(timezone.utc) >= expires_stamp:
            return Verdict("expired", f"envelope expired at {expires_stamp.isoformat()}")
        return Verdict("valid")

    def verify(
        self,
        envelope: dict[str, Any],
        *,
        request_id: str,
        now: datetime | None = None,
        revoked_key_ids: Any = None,
    ) -> bool:
        """Verify an envelope and bind it to the request it was issued for.

        Kept as a bool: ``docs/CLI.md`` promises ``janus share verify`` the
        same output, and a truthy status object at this call site would make
        an expired or malformed envelope read as valid. Callers that need the
        named status use :meth:`check`.
        """

        return self.check(
            envelope,
            request_id=request_id,
            now=now,
            revoked_key_ids=revoked_key_ids,
        ).valid

    def require_valid(
        self,
        envelope: dict[str, Any],
        *,
        request_id: str,
        now: datetime | None = None,
        revoked_key_ids: Any = None,
    ) -> dict[str, Any]:
        verdict = self.check(
            envelope,
            request_id=request_id,
            now=now,
            revoked_key_ids=revoked_key_ids,
        )
        if not verdict.valid:
            raise ShareVerificationError(
                "share signature is invalid or bound to another request "
                f"({verdict.status}{': ' + verdict.reason if verdict.reason else ''})"
            )
        return envelope

    def _sign(self, body: dict[str, Any]) -> str:
        return hmac.new(
            self._secret,
            canonical_json(body).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()


ED25519_ALGORITHM = "ed25519"
SIGNATURE_BYTES = 64
BUNDLE_FIELDS = frozenset(SIGNED_FIELDS)


@dataclass(frozen=True)
class Verdict:
    """Outcome of verifying a signed bundle, one status per failure mode.

    ``request`` carries the :class:`BundleRequest` the verifier built from the
    bytes it actually checked, so a caller reads the signed instants once and
    never re-reads the caller-supplied mapping afterwards (a ``dict`` subclass
    can answer differently on the second access). It is excluded from ``repr``
    and equality because the verdict's identity is its status and reason; the
    shape callers serialise does not change.
    """

    status: str
    reason: str = ""
    request: BundleRequest | None = field(default=None, repr=False, compare=False)

    @property
    def valid(self) -> bool:
        return self.status == "valid"


@dataclass(frozen=True)
class SignedBundle:
    """A bundle document plus the Ed25519 signature over its canonical bytes."""

    payload: dict[str, Any]
    signer: dict[str, str]
    signature: str
    algorithm: str = ED25519_ALGORITHM

    def to_dict(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm,
            "payload": self.payload,
            "signer": self.signer,
            "signature": self.signature,
        }


def sign_bundle(request: BundleRequest, identity: Any) -> SignedBundle:
    """Sign ``request`` with ``identity`` (a :class:`janus.share.keys.Identity`)."""

    payload = request.bundle_payload()
    signature = identity.sign(request.signed_bytes())
    return SignedBundle(
        payload=payload,
        signer={
            "algorithm": ED25519_ALGORITHM,
            "public_key": identity.public_key_b64(),
            "fingerprint": identity.fingerprint(),
        },
        signature=base64.b64encode(signature).decode("ascii"),
    )


def verify_bundle(
    signed: SignedBundle | Mapping[str, Any],
    trusted: Mapping[str, bytes | str],
    *,
    now: datetime | None = None,
    revoked_fingerprints: Any = None,
) -> Verdict:
    """Structure, signature, recomputed snapshot, sender invariants, then expiry.

    ``trusted`` maps a signer fingerprint to that signer's raw 32-byte Ed25519
    public key (a base64 string is accepted too). An empty mapping is
    ``unknown_signer``, never ``valid``. Signature is checked before expiry so
    an invalid signature can never be reported as merely ``expired``.

    The payload is then re-validated as a :class:`BundleRequest`, so a bundle
    this install could never have sent (an unknown ``kind``, an ``as_of`` after
    ``requested_at``, an ``expires_at`` at or before ``requested_at``) is
    ``malformed`` on the receiving side too. A signature proves who wrote a
    document, not that the document is a share request worth accepting.

    Timestamps must be re-rendered exactly as :meth:`BundleRequest.signed_bytes`
    renders them (the ``janus-share/1`` narrowing): ``Z``-suffixed UTC with no
    fractional seconds, because the archive format has no sub-second field and
    the sender truncates to the second. A ``+00:00`` suffix, another offset, or
    any fractional part (``.000Z`` included) is ``malformed`` and names the
    offending field, so an external sender knows the form to emit.

    ``revoked_fingerprints`` names signer fingerprints the receiver refuses. It is
    validated up front and checked after the structure, trusted lookup, signature
    and payload/sender invariant checks and before the expiry check: a forged
    signature stays ``invalid_signature``, an untrusted signer stays
    ``unknown_signer``, and a revoked+expired bundle is ``revoked``.
    """

    revoked = _revoked_fingerprint_set(revoked_fingerprints)
    if isinstance(signed, Mapping):
        try:
            bundle = _signed_from_mapping(signed)
        except (TypeError, ValueError, UnicodeError) as exc:
            return Verdict("malformed", str(exc))
    else:
        if not isinstance(signed, SignedBundle):
            return Verdict("malformed", "signed bundle must be an object")
        bundle = signed
    if bundle.algorithm != ED25519_ALGORITHM:
        return Verdict("malformed", f"unsupported algorithm: {bundle.algorithm!r}")
    if not isinstance(bundle.signer, Mapping):
        return Verdict("malformed", "signer must be an object")
    if set(bundle.signer) != {"algorithm", "public_key", "fingerprint"}:
        return Verdict("malformed", "signer must carry algorithm, public_key, fingerprint")
    if bundle.signer.get("algorithm") != ED25519_ALGORITHM:
        return Verdict("malformed", f"unsupported signer algorithm: {bundle.signer.get('algorithm')!r}")
    try:
        signature = base64.b64decode(bundle.signature, validate=True)
        public_key = base64.b64decode(bundle.signer["public_key"], validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        return Verdict("malformed", f"signature or key is not base64: {exc}")
    if len(signature) != SIGNATURE_BYTES:
        return Verdict("malformed", f"signature must be {SIGNATURE_BYTES} bytes")
    if len(public_key) != PUBLIC_KEY_BYTES:
        return Verdict("malformed", f"public_key must be {PUBLIC_KEY_BYTES} bytes")
    fingerprint = bundle.signer["fingerprint"]
    if (
        not isinstance(fingerprint, str)
        or len(fingerprint) != FINGERPRINT_HEX_LENGTH
        or any(char not in "0123456789abcdef" for char in fingerprint)
    ):
        return Verdict(
            "malformed",
            f"signer fingerprint must be {FINGERPRINT_HEX_LENGTH} lowercase hex characters",
        )
    # The carried fingerprint is part of the identity tuple: a receiver compares
    # it by eye, so it has to be derived from the key that actually verified.
    expected_fingerprint = hashlib.sha256(public_key).hexdigest()[:FINGERPRINT_HEX_LENGTH]
    if fingerprint != expected_fingerprint:
        return Verdict(
            "malformed",
            "signer fingerprint does not match the public key it was carried with",
        )

    payload = bundle.payload
    if not isinstance(payload, dict) or set(payload) != BUNDLE_FIELDS:
        return Verdict("malformed", "payload must carry exactly the bundle fields")
    if payload["spec_version"] != SPEC_VERSION:
        return Verdict("malformed", f"unsupported spec_version: {payload['spec_version']!r}")
    for name in SIGNED_FIELDS:
        if name == "payload":
            if not isinstance(payload[name], dict):
                return Verdict("malformed", "payload.payload must be an object")
        elif name == "snapshot_sha256":
            continue
        elif not isinstance(payload[name], str) or not payload[name]:
            return Verdict("malformed", f"{name} must be a non-empty string")
    if not isinstance(payload["snapshot_sha256"], str):
        return Verdict("malformed", "snapshot_sha256 must be a string")

    try:
        pinned = _trusted_keys(trusted)
    except (binascii.Error, TypeError, ValueError) as exc:
        return Verdict("malformed", f"trusted key set is not readable: {exc}")
    # The trust anchor is the fingerprint, not "any key in the file": a map that
    # happens to carry the right raw key under another label must not validate a
    # bundle, or an operator's "who signed this" answer would be improvised by
    # the sender rather than pinned by the receiver.
    trusted_key = pinned.get(fingerprint)
    if trusted_key is None:
        return Verdict("unknown_signer", "signer fingerprint is not in the trusted set")
    if trusted_key != base64.b64encode(public_key).decode("ascii"):
        return Verdict(
            "invalid_signature",
            "the trusted key for this fingerprint does not match the carried public key",
        )
    try:
        canonical = canonical_bundle_bytes(payload)
    except (TypeError, ValueError, UnicodeError) as exc:
        return Verdict("malformed", f"payload cannot be canonicalised: {exc}")
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, canonical)
    except InvalidSignature:
        return Verdict("invalid_signature", "signature does not match the payload")
    except (TypeError, ValueError) as exc:
        return Verdict("malformed", f"public key or signature is unusable: {exc}")
    if hashlib.sha256(canonical_bundle_bytes(payload["payload"])).hexdigest() != payload[
        "snapshot_sha256"
    ]:
        return Verdict("snapshot_mismatch", "snapshot_sha256 does not match the payload")

    # A receiver holds the sender to the same invariants the sender applies when
    # it builds a request, so a signature proves authorship of a *share request*
    # and not merely of some JSON. Without this, a trusted key could hand-sign an
    # unknown ``kind``, an ``as_of`` after ``requested_at``, or an ``expires_at``
    # at or before ``requested_at`` and still be told ``valid``, even though
    # ``BundleRequest`` refuses the very same document (``bundle.py:109-112``).
    # The round-trip check additionally refuses a payload whose re-serialised
    # form differs from the bytes that were signed.
    try:
        request = BundleRequest.model_validate(payload)
    except OverflowError:
        # A hand-signed document can name an instant at the edge of the calendar
        # (``0001-01-01T00:00:00+14:00``, ``9999-12-31T23:59:59-14:00``). Pydantic
        # normalises datetimes to UTC, and that conversion overflows; the receiver
        # must return ``malformed`` rather than let OverflowError escape.
        for name in ("as_of", "requested_at", "issued_at", "expires_at"):
            try:
                _parse_time(payload[name])
            except OverflowError:
                return Verdict(
                    "malformed",
                    f"{name} is out of the representable timestamp range",
                )
            except (TypeError, ValueError):
                continue
        return Verdict("malformed", "timestamp is out of the representable range")
    except (TypeError, ValueError, UnicodeError) as exc:
        return Verdict(
            "malformed",
            f"payload is not a valid share request: {_short_reason(exc)}",
        )
    canonical_request = request.signed_bytes()
    if canonical_request != canonical:
        rendered = request.signed_view()
        for name in ("as_of", "requested_at", "issued_at", "expires_at"):
            if payload[name] != rendered[name]:
                return Verdict(
                    "malformed",
                    f"{name} is not in canonical form (Z-suffixed UTC exactly as "
                    f"signed_bytes() renders it): {payload[name]!r}",
                )
        return Verdict(
            "malformed",
            "payload is not a valid share request: it does not re-serialise to the "
            "signed bytes",
        )

    parsed: dict[str, datetime] = {}
    for name in ("as_of", "requested_at", "issued_at", "expires_at"):
        try:
            parsed[name] = _parse_time(payload[name])
        except OverflowError:
            return Verdict(
                "malformed", f"{name} is out of the representable timestamp range"
            )
        except (TypeError, ValueError) as exc:
            return Verdict("malformed", f"{name} is not an ISO timestamp: {exc}")
    if fingerprint in revoked:
        return Verdict("revoked", f"signer fingerprint {fingerprint} is revoked")
    expires_at = parsed["expires_at"]
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    # The expiry instant itself is already too late, matching ``sign_approved``
    # (``moment >= expires_at``): sender and receiver must not disagree about
    # whether the same instant is still inside the approval window.
    if moment.astimezone(timezone.utc) >= expires_at:
        return Verdict("expired", f"bundle expired at {expires_at.isoformat()}")
    return Verdict("valid", request=request)


def _short_reason(exc: BaseException, limit: int = 400) -> str:
    """Keep pydantic's ``input_value`` blob out of CLI and audit output."""

    text = str(exc)
    return text if len(text) <= limit else text[:limit] + "..."


def _trusted_keys(trusted: Mapping[str, bytes | str]) -> dict[str, str]:
    """Fingerprint → base64 raw public key, so a trust decision is by identity."""

    if not isinstance(trusted, Mapping):
        raise TypeError("trusted must map a fingerprint to raw public key bytes")
    keys: dict[str, str] = {}
    for name, value in trusted.items():
        if isinstance(value, str):
            encoded = base64.b64encode(base64.b64decode(value, validate=True)).decode("ascii")
        else:
            encoded = base64.b64encode(bytes(value)).decode("ascii")
        keys[str(name)] = encoded
    return keys


def _signed_from_mapping(raw: Mapping[str, Any]) -> SignedBundle:
    if set(raw) != {"algorithm", "payload", "signer", "signature"}:
        raise ValueError("signed bundle must carry algorithm, payload, signer, signature")
    payload = raw["payload"]
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    signer = raw["signer"]
    if not isinstance(signer, dict):
        raise ValueError("signer must be an object")
    algorithm = raw["algorithm"]
    signature = raw["signature"]
    if not isinstance(algorithm, str) or not isinstance(signature, str):
        raise ValueError("algorithm and signature must be strings")
    return SignedBundle(
        payload=payload,
        signer={str(name): str(value) for name, value in signer.items()},
        signature=signature,
        algorithm=algorithm,
    )
