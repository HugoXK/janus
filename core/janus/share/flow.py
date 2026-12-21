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
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .approval import approval_stamp_path, build_stamp, require_stamp, verify_approval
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

# A request id is also a file name, so it is constrained to the uuid4 hex form
# the model mints: ``../../notes`` must never become a path component, and the
# same rule keeps ``nonce`` (a replay-store key) free of separators.
_IDENTIFIER = re.compile(r"\A[0-9a-f]{32}\Z")


def _checked(request_id: str) -> str:
    if not isinstance(request_id, str) or not _IDENTIFIER.match(request_id):
        raise ValueError(
            f"share request id {request_id!r} is not a 32-character lowercase hex id"
        )
    return request_id


def _contained(path: Path, out: str | Path) -> Path:
    """Refuse any resolved path that leaves ``out`` (defence in depth)."""

    root = Path(out).resolve()
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"share path {path} escapes {root}")
    return path


def _atomic_write(path: Path, text: str, out: str | Path) -> Path:
    """Write ``text`` to ``path`` atomically, ``0600``, never following a link.

    ``mkstemp`` in the destination directory then ``os.replace``: the bundle or
    request appears complete or not at all, a planted symlink is replaced rather
    than written through, and the mode is set before the name is visible.
    """

    _contained(path, out)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return path


def _write(path: Path, request: BundleRequest, out: str | Path) -> Path:
    return _atomic_write(
        path,
        json.dumps(request.bundle_payload(), indent=2, sort_keys=True) + "\n",
        out,
    )


def _pending(out: str | Path, request_id: str) -> Path:
    return Path(out) / PENDING_DIR / f"{_checked(request_id)}.json"


def _approved(out: str | Path, request_id: str) -> Path:
    return Path(out) / APPROVED_DIR / f"{_checked(request_id)}.json"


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

    path = _write(_pending(out, request.id), request, out)
    audit.append("requested", request_id=request.id, actor=request.requested_by, at=at)
    return path


def approve(
    request_id: str,
    by: str,
    out: str | Path,
    audit: AuditLog,
    *,
    at: datetime | None = None,
    identity: Identity | None = None,
    allow_self_approval: bool = False,
) -> BundleRequest:
    """Move a pending request to approved and stamp the signed decision."""

    pending = _pending(out, request_id)
    if not pending.exists():
        if _approved(out, request_id).exists():
            raise ValueError(f"share request {request_id} was already approved")
        raise KeyError(f"no pending share request {request_id}")
    target = _approved(out, request_id)
    request = load_request(pending)
    if identity is None:
        raise ValueError(f"share request {request_id} needs the approver's identity to be stamped")
    self_approval = by == request.requested_by or identity.fingerprint() == request.requested_by
    if self_approval and not allow_self_approval:
        raise ValueError(f"self_approval: {by} requested {request_id}; pass --allow-self-approval to record the override")
    moment = at if at is not None else datetime.now(timezone.utc)
    _write(target, request, out)
    stamp = build_stamp(request, by, identity, moment, self_approval)
    _atomic_write(approval_stamp_path(out, request_id), json.dumps(stamp, indent=2, sort_keys=True) + "\n", out)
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
    raw = json.loads(path.read_text(encoding="utf-8"))
    require_stamp(out, request_id, raw)
    request = load_request(path)
    moment = at if at is not None else datetime.now(timezone.utc)
    expires_at = request.expires_at
    if expires_at is None or moment >= expires_at:
        raise ValueError(f"share request {request_id} expired at {expires_at}")
    signed = sign_bundle(request, identity)
    bundle = Path(out) / f"{_checked(request_id)}.bundle.json"
    _atomic_write(
        bundle, json.dumps(signed.to_dict(), indent=2, sort_keys=True) + "\n", out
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
    approval: Mapping[str, Any] | str | Path | None = None,
    revoked_fingerprints: Any = None,
) -> Verdict:
    """Verify ``bundle`` and record one ``accepted`` line when it is valid.

    A nonce already present in the log is ``replayed`` and writes nothing; an
    unusable bundle keeps its own verdict and also writes nothing. A signer
    fingerprint in ``revoked_fingerprints`` returns ``revoked`` before the audit
    critical section, so no ``accepted`` line or nonce is written and the bundle
    stays unconsumed.
    """

    document: Any = bundle
    if isinstance(bundle, (str, Path)):
        try:
            document = json.loads(Path(bundle).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return Verdict("malformed", f"bundle file is not readable JSON: {bundle}")
    verdict = verify_bundle(
        document, trusted, now=now, revoked_fingerprints=revoked_fingerprints
    )
    if not verdict.valid:
        return verdict
    request = verdict.request
    approval_verdict = verify_approval(approval, trusted, request, now=now) if approval is not None else None
    if approval_verdict is not None and approval_verdict.status not in ("approval_verified", "approval_verified_self"):
        return approval_verdict
    nonce = request.nonce if request is not None else None
    # The log is the replay store, so the check and the line it authorises are
    # one critical section: without the lock two accepts both read the nonce as
    # absent and both record it (Security's 4-thread probe: 89/100 rounds).
    with audit.exclusive():
        if nonce and nonce in audit.accepted_nonces():
            return Verdict("replayed", f"bundle nonce {nonce} was already accepted")
        # The section above is the lock: append_locked() documents that the
        # caller owns it. A plain append() here would take the flock a second
        # time and deadlock.
        audit.append_locked(
            "accepted",
            request_id=request.id if request is not None else "unknown",
            actor=actor,
            detail=nonce,
            at=now,
        )
    if approval_verdict is not None:
        return Verdict(approval_verdict.status, approval_verdict.reason, request=request)
    return verdict


def accept_file(
    path: str | Path,
    trusted: Mapping[str, bytes | str],
    audit: AuditLog,
    *,
    now: datetime | None = None,
    actor: str = "local",
    approval: Mapping[str, Any] | str | Path | None = None,
    revoked_fingerprints: Any = None,
) -> Verdict:
    return accept(
        Path(path),
        trusted,
        audit,
        now=now,
        actor=actor,
        approval=approval,
        revoked_fingerprints=revoked_fingerprints,
    )
