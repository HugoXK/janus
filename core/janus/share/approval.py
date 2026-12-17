"""Signed approval stamps bound to request id, nonce and expiry (#817)."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .bundle import _iso_utc, canonical_bytes
from .keys import Identity
from .signing import Verdict

APPROVAL_STAMP_SUFFIX = ".approval.json"


def approval_stamp_path(out: str | Path, request_id: str) -> Path:
    return Path(out) / ".approved" / f"{request_id}{APPROVAL_STAMP_SUFFIX}"


def build_stamp(request: Any, approver: str, identity: Identity, decided_at: datetime, overridden: bool) -> dict[str, Any]:
    """Sign the decision over the request fields it binds."""

    stamp: dict[str, Any] = {
        "version": 1, "request_id": request.id, "nonce": request.nonce, "snapshot_sha256": request.snapshot_sha256,
        "approver": approver, "decided_at": _iso_utc(decided_at), "expires_at": _iso_utc(request.expires_at),
        "self_approval_override": overridden,
        "signer": {"fingerprint": identity.fingerprint(), "public_key": identity.public_key_b64()},
    }
    stamp["signature"] = base64.b64encode(identity.sign(canonical_bytes(stamp))).decode("ascii")
    return stamp


def _wanted(request: Any) -> dict[str, Any]:
    if isinstance(request, Mapping):
        return {"request_id": request.get("id"), "nonce": request.get("nonce"),
                "snapshot_sha256": request.get("snapshot_sha256"), "expires_at": request.get("expires_at")}
    return {"request_id": request.id, "nonce": request.nonce,
            "snapshot_sha256": request.snapshot_sha256, "expires_at": _iso_utc(request.expires_at)}


def _mismatch(stamp: Mapping[str, Any], request: Any) -> str | None:
    for field, value in _wanted(request).items():
        if stamp.get(field) != value:
            return f"stamp {field} is {stamp.get(field)!r}, the request says {value!r}"
    return None


def require_stamp(out: str | Path, request_id: str, request: Any) -> dict[str, Any]:
    path = approval_stamp_path(out, request_id)
    if not path.exists():
        raise ValueError(f"approval_missing: share request {request_id} has no signed approval stamp; run `janus gate approve` again")
    try:
        stamp = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"approval_mismatch: stamp is not valid JSON: {exc}") from exc
    if not isinstance(stamp, dict):
        raise ValueError(f"approval_mismatch: stamp {path} is not a JSON object")
    mismatch = _mismatch(stamp, request)
    if mismatch:
        raise ValueError(f"approval_mismatch: {mismatch}")
    return stamp


def verify_approval(approval: Mapping[str, Any] | str | Path, trusted: Mapping[str, bytes | str], request: Any, *, now: datetime | None = None) -> Verdict:
    document: Any = approval
    if isinstance(approval, (str, Path)):
        try:
            document = json.loads(Path(approval).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return Verdict("malformed", "approval stamp is not readable JSON")
    signer = document.get("signer") if isinstance(document, dict) else None
    fingerprint = signer.get("fingerprint") if isinstance(signer, dict) else None
    signature = document.get("signature") if isinstance(document, dict) else None
    if not isinstance(fingerprint, str) or not isinstance(signature, str):
        return Verdict("malformed", "approval stamp is missing signer fingerprint or signature")
    if fingerprint not in trusted:
        return Verdict("unknown_signer", f"approval signer {fingerprint} is not in the roster")
    try:
        raw = trusted[fingerprint]
        Ed25519PublicKey.from_public_bytes(raw if isinstance(raw, bytes) else base64.b64decode(raw)).verify(
            base64.b64decode(signature), canonical_bytes({k: v for k, v in document.items() if k != "signature"})
        )
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        return Verdict("invalid_signature", "approval stamp signature does not verify")
    if request is None:
        return Verdict("malformed", "bundle carried no request to match the approval")
    mismatch = _mismatch(document, request)
    if mismatch:
        return Verdict("approval_mismatch", mismatch)
    expires_at = document.get("expires_at")
    if isinstance(expires_at, str) and (now or datetime.now(UTC)) >= datetime.fromisoformat(expires_at.replace("Z", "+00:00")):
        return Verdict("expired", f"approval expired at {expires_at}")
    if document.get("approver") == request.requested_by or fingerprint == request.requested_by:
        if document.get("self_approval_override") is not True:
            return Verdict("self_approval", "an approver cannot approve their own request")
        return Verdict("approval_verified_self", "")
    return Verdict("approval_verified", "")
