"""Ed25519-signed audit checkpoints for off-machine anchoring (#728 follow-up).

The hash chain in :mod:`janus.memory.audit` proves *internal* consistency: a row
cannot be rewritten without changing every later hash. It does not prove that a
chain prefix existed at a point in time, because a process that can rewrite the
SQLite file can also rewrite the head. ``janus audit export`` already writes the
head checkpoint, but a JSON file is only as trustworthy as the disk it sits on.

This module turns that checkpoint into a small, self-contained anchor:

* the anchor names its algorithm and key id, so a verifier never has to guess;
* its signature covers the canonical JSON of the version, algorithm, key id,
  signed-at timestamp and the checkpoint itself;
* verification is offline and needs only the public key, so an operator can
  publish the anchor next to a release, email it, or write it to object storage
  with an immutability policy.

Only Ed25519 is accepted. A key of another type is refused by name rather than
silently reinterpreted. The signing key is read from a file (PEM or a raw
32-byte seed) or from ``JANUS_AUDIT_KEY``; it is never logged or echoed.
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Union

from .audit import AuditCheckpoint, AuditError

#: The anchor envelope is versioned separately from the chain: a verifier can
#: accept an older chain and still understand this file.
ANCHOR_VERSION = "audit-anchor-v1"
ALGORITHM = "ed25519"
SIGNATURE_FIELD = "signature"
SIGNED_FIELDS: tuple[str, ...] = (
    "version",
    "algorithm",
    "key_id",
    "signed_at",
    "checkpoint",
)
MAX_ANCHOR_BYTES = 64 * 1024
ENV_SIGNING_KEY = "JANUS_AUDIT_KEY"
ENV_PUBLIC_KEY = "JANUS_AUDIT_PUBLIC_KEY"
ENV_KEY_ID = "JANUS_AUDIT_KEY_ID"


class CheckpointSignatureError(AuditError):
    """An anchor cannot be signed or verified.

    ``code`` is stable for callers; ``detail`` is safe to print and never
    includes key material.
    """

    code = "checkpoint_signature_invalid"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        self.detail = detail
        if code is not None:
            self.code = code
        super().__init__(detail)


class SignatureUnavailableError(CheckpointSignatureError):
    """The ``cryptography`` dependency that Ed25519 needs is missing."""

    code = "signature_unavailable"


def canonical_bytes(payload: Any) -> bytes:
    """Deterministic bytes for the signed body.

    ``allow_nan=False`` keeps the input valid RFC-8259 JSON; a NaN would make
    two verifiers disagree about the signed bytes.
    """

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _load_private_key(source: Union[str, Path, bytes]) -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise SignatureUnavailableError(
            "signing an audit anchor needs the 'cryptography' dependency, "
            "which is not installed"
        ) from exc

    raw = _read_key_bytes(source)
    if raw.startswith(b"-----BEGIN"):
        try:
            key = load_pem_private_key(raw, password=None)
        except (ValueError, TypeError) as exc:
            raise CheckpointSignatureError(
                "audit signing key is not a valid unencrypted PEM private key"
            ) from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise CheckpointSignatureError(
                f"audit signing key must be Ed25519, not {type(key).__name__}"
            )
        return key
    if len(raw) != 32:
        raise CheckpointSignatureError(
            "audit signing key must be a 32-byte Ed25519 seed or a PEM key"
        )
    try:
        return Ed25519PrivateKey.from_private_bytes(raw)
    except (ValueError, TypeError) as exc:
        raise CheckpointSignatureError("audit signing key is not a valid Ed25519 seed") from exc


def _load_public_key(source: Union[str, Path, bytes]) -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise SignatureUnavailableError(
            "verifying an audit anchor needs the 'cryptography' dependency, "
            "which is not installed"
        ) from exc

    raw = _read_key_bytes(source)
    if raw.startswith(b"-----BEGIN"):
        try:
            key = load_pem_public_key(raw)
        except (ValueError, TypeError) as exc:
            raise CheckpointSignatureError(
                "audit public key is not a valid PEM public key"
            ) from exc
        if not isinstance(key, Ed25519PublicKey):
            raise CheckpointSignatureError(
                f"audit public key must be Ed25519, not {type(key).__name__}"
            )
        return key
    if len(raw) != 32:
        raise CheckpointSignatureError(
            "audit public key must be a 32-byte Ed25519 key or a PEM key"
        )
    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except (ValueError, TypeError) as exc:
        raise CheckpointSignatureError("audit public key is not a valid Ed25519 key") from exc


def _read_key_bytes(source: Union[str, Path, bytes]) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    path = Path(source).expanduser()
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CheckpointSignatureError(f"cannot read audit key: {exc}") from exc


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise CheckpointSignatureError(f"audit anchor field {field!r} must be a non-empty string")
    return value


def sign_checkpoint(
    checkpoint: AuditCheckpoint,
    private_key: Union[str, Path, bytes],
    *,
    key_id: str = "local",
    signed_at: Union[datetime, str, None] = None,
) -> dict[str, Any]:
    """Return a signed anchor for ``checkpoint``.

    ``checkpoint`` is an :class:`AuditCheckpoint`; the returned mapping is plain
    JSON-safe data. ``signed_at`` defaults to the current UTC instant and is
    covered by the signature, so a verifier can reject a replayed anchor when
    the caller has a freshness policy.
    """

    if not isinstance(checkpoint, AuditCheckpoint):
        raise CheckpointSignatureError("sign_checkpoint needs an AuditCheckpoint")
    if not key_id:
        raise CheckpointSignatureError("key_id must not be empty")
    key = _load_private_key(private_key)
    stamp = _stamp(signed_at)
    body: dict[str, Any] = {
        "version": ANCHOR_VERSION,
        "algorithm": ALGORITHM,
        "key_id": key_id,
        "signed_at": stamp,
        "checkpoint": checkpoint.as_dict(),
    }
    signature = key.sign(canonical_bytes(body))
    return {**body, SIGNATURE_FIELD: base64.b64encode(signature).decode("ascii")}


def verify_checkpoint_anchor(
    anchor: Mapping[str, Any],
    public_key: Union[str, Path, bytes],
) -> AuditCheckpoint:
    """Verify an anchor and return the checkpoint it commits to.

    Every structural failure is a :class:`CheckpointSignatureError`; a valid
    JSON file with a bad signature is not a crash.
    """

    if not isinstance(anchor, Mapping):
        raise CheckpointSignatureError("audit anchor must be a JSON object")
    version = anchor.get("version")
    if version != ANCHOR_VERSION:
        raise CheckpointSignatureError(
            f"unsupported audit anchor version {version!r}; this build reads {ANCHOR_VERSION!r}",
            code="anchor_version_unsupported",
        )
    algorithm = anchor.get("algorithm")
    if algorithm != ALGORITHM:
        raise CheckpointSignatureError(
            f"unsupported audit anchor algorithm {algorithm!r}; this build reads {ALGORITHM!r}",
            code="anchor_algorithm_unsupported",
        )
    _require_text(anchor.get("key_id"), "key_id")
    _require_text(anchor.get("signed_at"), "signed_at")
    raw_checkpoint = anchor.get("checkpoint")
    if not isinstance(raw_checkpoint, Mapping):
        raise CheckpointSignatureError("audit anchor checkpoint must be an object")
    checkpoint = _checkpoint(raw_checkpoint)
    signature_text = anchor.get(SIGNATURE_FIELD)
    if not isinstance(signature_text, str) or not signature_text:
        raise CheckpointSignatureError("audit anchor has no signature")
    try:
        signature = base64.b64decode(signature_text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CheckpointSignatureError("audit anchor signature is not valid base64") from exc
    body = {field: anchor[field] for field in SIGNED_FIELDS}
    key = _load_public_key(public_key)
    try:
        from cryptography.exceptions import InvalidSignature
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise SignatureUnavailableError(
            "verifying an audit anchor needs the 'cryptography' dependency, "
            "which is not installed"
        ) from exc
    try:
        key.verify(signature, canonical_bytes(body))
    except InvalidSignature as exc:
        raise CheckpointSignatureError(
            "audit anchor signature does not match its checkpoint",
            code="anchor_signature_mismatch",
        ) from exc
    return checkpoint


def read_anchor(path: Union[str, Path]) -> dict[str, Any]:
    """Read an anchor with a size cap before parsing it."""

    target = Path(path)
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise CheckpointSignatureError(f"cannot read audit anchor: {exc}") from exc
    if size > MAX_ANCHOR_BYTES:
        raise CheckpointSignatureError(
            f"audit anchor is {size} bytes, over the {MAX_ANCHOR_BYTES}-byte cap"
        )
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise CheckpointSignatureError(f"cannot read audit anchor: {exc}") from exc
    if len(raw) > MAX_ANCHOR_BYTES:
        raise CheckpointSignatureError(
            f"audit anchor grew to {len(raw)} bytes, over the {MAX_ANCHOR_BYTES}-byte cap"
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointSignatureError(f"audit anchor is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CheckpointSignatureError("audit anchor must be a JSON object")
    return data


def write_anchor(anchor: Mapping[str, Any], path: Union[str, Path]) -> None:
    """Write an anchor as deterministic JSON with a trailing newline."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(dict(anchor), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _checkpoint(raw: Mapping[str, Any]) -> AuditCheckpoint:
    try:
        count = int(raw["count"])
        head_seq = int(raw["head_seq"])
        head_hash = str(raw["head_hash"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointSignatureError(
            "audit anchor checkpoint needs integer count/head_seq and a head_hash"
        ) from exc
    if count < 0 or head_seq < 0:
        raise CheckpointSignatureError("audit anchor checkpoint values must be non-negative")
    if not head_hash:
        raise CheckpointSignatureError("audit anchor checkpoint head_hash must not be empty")
    return AuditCheckpoint(count=count, head_seq=head_seq, head_hash=head_hash)


def _stamp(value: Union[datetime, str, None]) -> str:
    if value is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise CheckpointSignatureError("signed_at must be an ISO-8601 timestamp") from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise CheckpointSignatureError("signed_at must be timezone-aware")
    return moment.astimezone(timezone.utc).isoformat()


def key_id_from_env(environ: Mapping[str, str]) -> str:
    """The configured key id, or ``local`` when the operator names none."""

    return environ.get(ENV_KEY_ID) or "local"
