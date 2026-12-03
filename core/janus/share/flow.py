"""Two-step approval gate over signed share bundles (#22).

A request is a file under ``<out>/.pending/``; approval moves it to
``<out>/.approved/``; only an approved, unexpired request can be signed, and the
signature is only written once. A rejection deletes the request and writes no
bundle. Every transition is one line in the :class:`~janus.share.audit.AuditLog`,
which is also the replay store: an accepted nonce cannot be accepted again.

Re-signing an approved request is allowed while it is unexpired and still
approved; it produces a fresh nonce under the same ``request_id``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .audit import AuditLog
from .bundle import BundleRequest
from .keys import Identity
from .signing import SignedBundle, Verdict, sign_bundle, verify_bundle

__all__ = [
    "APPROVED_DIR",
    "PENDING_DIR",
    "accept",
    "accept_file",
    "approve",
    "load_request",
    "reject",
    "request_share",
    "sign_approved",
]

PENDING_DIR = ".pending"
APPROVED_DIR = ".approved"


def _write(path: Path, request: BundleRequest) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(request.bundle_payload(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _pending(out: str | Path, request_id: str) -> Path:
    return Path(out) / PENDING_DIR / f"{request_id}.json"


def _approved(out: str | Path, request_id: str) -> Path:
    return Path(out) / APPROVED_DIR / f"{request_id}.json"


def load_request(path: str | Path) -> BundleRequest:
    return BundleRequest.model_validate_json(Path(path).read_text(encoding="utf-8"))


def request_share(
    request: BundleRequest,
    out: str | Path,
    audit: AuditLog,
    *,
    at: datetime | None = None,
) -> Path:
    """Stage ``request`` as pending and log ``requested``."""

    path = _write(_pending(out, request.id), request)
    audit.append("requested", request_id=request.id, actor=request.requested_by, at=at)
    return path


def approve(
    request_id: str,
    by: str,
    out: str | Path,
    audit: AuditLog,
    *,
    at: datetime | None = None,
) -> BundleRequest:
    """Move a pending request to approved; a second decision on it raises."""

    pending = _pending(out, request_id)
    if not pending.exists():
        if _approved(out, request_id).exists():
            raise ValueError(f"share request {request_id} was already approved")
        raise KeyError(f"no pending share request {request_id}")
    target = _approved(out, request_id)
    request = load_request(pending)
    _write(target, request)
    pending.unlink()
    audit.append("approved", request_id=request.id, actor=by, at=at)
    return request


def reject(
    request_id: str,
    by: str,
    reason: str,
    out: str | Path,
    audit: AuditLog,
    *,
    at: datetime | None = None,
) -> None:
    """Delete a pending request and log the decision; no bundle is written."""

    pending = _pending(out, request_id)
    if not pending.exists():
        if _approved(out, request_id).exists():
            raise ValueError(f"share request {request_id} was already approved")
        raise KeyError(f"no pending share request {request_id}")
    request = load_request(pending)
    pending.unlink()
    audit.append("rejected", request_id=request.id, actor=by, detail=reason, at=at)


def sign_approved(
    request_id: str,
    identity: Identity,
    out: str | Path,
    audit: AuditLog,
    *,
    at: datetime | None = None,
) -> SignedBundle:
    """Sign an approved, unexpired request and write ``<out>/<id>.bundle.json``."""

    path = _approved(out, request_id)
    if not path.exists():
        raise ValueError(f"share request {request_id} is not approved")
    request = load_request(path)
    moment = at if at is not None else datetime.now(timezone.utc)
    expires_at = request.expires_at
    if expires_at is None or moment >= expires_at:
        raise ValueError(f"share request {request_id} expired at {expires_at}")
    signed = sign_bundle(request, identity)
    bundle = Path(out) / f"{request_id}.bundle.json"
    bundle.write_text(
        json.dumps(signed.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    audit.append("signed", request_id=request.id, actor=identity.fingerprint(), at=moment)
    return signed


def accept(
    bundle: SignedBundle | Mapping[str, Any] | str | Path,
    trusted: Mapping[str, bytes | str],
    audit: AuditLog,
    *,
    now: datetime | None = None,
    actor: str = "local",
) -> Verdict:
    """Verify ``bundle`` and record one ``accepted`` line when it is valid.

    A nonce already present in the log is ``replayed`` and writes nothing; an
    unusable bundle keeps its own verdict and also writes nothing.
    """

    document: Any = bundle
    if isinstance(bundle, (str, Path)):
        try:
            document = json.loads(Path(bundle).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return Verdict("malformed", f"bundle file is not readable JSON: {bundle}")
    verdict = verify_bundle(document, trusted, now=now)
    if not verdict.valid:
        return verdict
    request = verdict.request
    nonce = request.nonce if request is not None else None
    if nonce and nonce in audit.accepted_nonces():
        return Verdict("replayed", f"bundle nonce {nonce} was already accepted")
    audit.append(
        "accepted",
        request_id=request.id if request is not None else "unknown",
        actor=actor,
        detail=nonce,
        at=now,
    )
    return verdict


def accept_file(
    path: str | Path,
    trusted: Mapping[str, bytes | str],
    audit: AuditLog,
    *,
    now: datetime | None = None,
    actor: str = "local",
) -> Verdict:
    return accept(Path(path), trusted, audit, now=now, actor=actor)
