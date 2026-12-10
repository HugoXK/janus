"""Detached Ed25519 signatures for a published leaderboard.

A leaderboard is a file a reader may quote; the renderer already makes it
deterministic and carries the manifest digest. That proves the tool did not
change, not that the file is the one the publisher signed. This module adds a
detached signature over the exact Markdown bytes, so verification needs only the
file and a public key obtained out of band: no pack, no manifest, no rerun.

The signature envelope is canonical JSON signed with Ed25519. Its ``key_id`` is
the same short fingerprint the share identity uses, and the algorithm is spelled
out so a reader never has to infer it. The Markdown itself is not modified.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

SIGNATURE_VERSION = "leaderboard-signature-v1"
SIGNATURE_ALGORITHM = "ed25519"
PUBLIC_KEY_BYTES = 32
FINGERPRINT_HEX_LENGTH = 16
SIGNATURE_FIELDS = (
    "version",
    "algorithm",
    "key_id",
    "markdown_sha256",
    "signature",
)


class LeaderboardSignatureError(ValueError):
    """A signature file is malformed, or the bytes do not verify."""


class _Identity(Protocol):
    def sign(self, data: bytes) -> bytes: ...

    def public_key_bytes(self) -> bytes: ...

    def fingerprint(self) -> str: ...


def canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def markdown_digest(markdown: bytes) -> str:
    return hashlib.sha256(markdown).hexdigest()


def _signed_body(key_id: str, digest: str) -> bytes:
    return canonical_bytes(
        {
            "version": SIGNATURE_VERSION,
            "algorithm": SIGNATURE_ALGORITHM,
            "key_id": key_id,
            "markdown_sha256": digest,
        }
    )


def sign_leaderboard(markdown: bytes, identity: _Identity) -> dict[str, Any]:
    """Return the envelope for ``markdown``; pure apart from the key."""

    if not isinstance(markdown, (bytes, bytearray)) or not markdown:
        raise LeaderboardSignatureError("leaderboard bytes must be non-empty")
    digest = markdown_digest(bytes(markdown))
    key_id = identity.fingerprint()
    signature = identity.sign(_signed_body(key_id, digest))
    return {
        "version": SIGNATURE_VERSION,
        "algorithm": SIGNATURE_ALGORITHM,
        "key_id": key_id,
        "markdown_sha256": digest,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def write_signature(path: str | Path, envelope: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(envelope, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return target


def load_signature(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LeaderboardSignatureError(f"cannot read {target}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LeaderboardSignatureError(f"{target} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise LeaderboardSignatureError(f"{target} must hold a JSON object")
    missing = [field for field in SIGNATURE_FIELDS if field not in payload]
    if missing:
        raise LeaderboardSignatureError(
            f"{target} is missing " + ", ".join(missing)
        )
    if payload["version"] != SIGNATURE_VERSION:
        raise LeaderboardSignatureError(
            f"{target} has version {payload['version']!r}; expected {SIGNATURE_VERSION!r}"
        )
    if payload["algorithm"] != SIGNATURE_ALGORITHM:
        raise LeaderboardSignatureError(
            f"{target} has algorithm {payload['algorithm']!r}; expected {SIGNATURE_ALGORITHM!r}"
        )
    return payload


def decode_public_key(value: str) -> Ed25519PublicKey:
    """Decode a raw 32-byte Ed25519 public key in base64."""

    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise LeaderboardSignatureError("public key is not valid base64") from exc
    if len(raw) != PUBLIC_KEY_BYTES:
        raise LeaderboardSignatureError(
            f"public key must be {PUBLIC_KEY_BYTES} raw bytes, got {len(raw)}"
        )
    return Ed25519PublicKey.from_public_bytes(raw)


def verify_leaderboard(
    markdown: bytes,
    envelope: Mapping[str, Any],
    public_key_b64: str,
) -> None:
    """Raise unless ``envelope`` is this key's signature over ``markdown``."""

    missing = [field for field in SIGNATURE_FIELDS if field not in envelope]
    if missing:
        raise LeaderboardSignatureError("signature is missing " + ", ".join(missing))
    if envelope["version"] != SIGNATURE_VERSION:
        raise LeaderboardSignatureError("signature version is not supported")
    if envelope["algorithm"] != SIGNATURE_ALGORITHM:
        raise LeaderboardSignatureError("signature algorithm is not ed25519")
    key = decode_public_key(public_key_b64)
    expected_key_id = hashlib.sha256(
        key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).hexdigest()[:FINGERPRINT_HEX_LENGTH]
    if envelope["key_id"] != expected_key_id:
        raise LeaderboardSignatureError(
            f"signature key_id {envelope['key_id']!r} does not match the supplied key"
        )
    digest = markdown_digest(bytes(markdown))
    if envelope["markdown_sha256"] != digest:
        raise LeaderboardSignatureError(
            "the leaderboard bytes do not match the signature's markdown_sha256"
        )
    try:
        signature = base64.b64decode(str(envelope["signature"]), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise LeaderboardSignatureError("signature is not valid base64") from exc
    try:
        key.verify(signature, _signed_body(str(envelope["key_id"]), digest))
    except InvalidSignature as exc:
        raise LeaderboardSignatureError("signature does not verify") from exc
