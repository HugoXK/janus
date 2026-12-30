"""Content-addressed blob storage and read-only near-duplicate detection.

Blobs live at ``<root>/<aa>/<digest>``; :func:`find_near_duplicates` and
:meth:`LocalBlobStore.near_duplicates` add an optional read-only scan for
near-duplicate *text* blobs and never write, merge or delete blobs.

Similarity is the max of 3-word-shingle Jaccard
(``NEAR_DUPLICATE_SHINGLE_SIZE``) and smoothed word-edit similarity
``1 - word_edit_distance / (longest_words + 3)`` over whitespace-normalized,
case-folded UTF-8 text; default ``NEAR_DUPLICATE_DEFAULT_THRESHOLD`` is 0.8.
From two words up a one-word replacement scores >= 0.8 (one-word blobs only
pair when exact); empty/whitespace-only blobs never group. Sorted digest order
makes output independent of ``PYTHONHASHSEED``, insertion and filesystem order.
Non-UTF-8 blobs, vanished/unreadable files and full sealed envelopes
(``janus1.<key>.<nonce>.<ct>`` / ``januswrap1.<nonce>.<ct>``) are skipped;
an empty or missing root returns an empty report. Pairwise scoring is O(n^2)
in time with no sub-threshold score map. Blobs have no bitemporal column: this
covers the current directory with the ``as_of`` semantics of ``janus blob metrics`` (a snapshot of disk now, never a fake mtime filter).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from janus.memory.encryption import (
    TOKEN_PREFIX,
    WRAP_PREFIX,
    PlaintextBlobError,
    Sealer,
)

from ..memory.store import JanusStore

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")

#: A blob written by an ingest that has not yet recorded ``raw_hash`` on its
#: observation is indistinguishable from an orphan. GC therefore leaves blobs
#: whose mtime is inside this window alone. Ingest also writes the blob before
#: the row, so this only covers the gap between the two writes and clock skew;
#: stopping ingest before a real GC is still the safe operation.
BLOB_GC_GRACE = timedelta(minutes=5)

#: Default similarity threshold for :func:`find_near_duplicates`.
NEAR_DUPLICATE_DEFAULT_THRESHOLD = 0.8
#: Number of words per shingle in the near-duplicate similarity metric.
NEAR_DUPLICATE_SHINGLE_SIZE = 3
_EDIT_SMOOTHING = 3
_Features = tuple[frozenset, tuple[str, ...]]


@dataclass(frozen=True)
class NearDuplicateGroup:
    """Near-duplicate group: sorted ``digests`` and minimum pairwise similarity."""

    digests: tuple[str, ...]
    similarity: float


@dataclass(frozen=True)
class NearDuplicateReport:
    """Read-only near-duplicate scan of the current blob directory."""

    threshold: float
    shingle_size: int
    scanned: int
    text_blobs: int
    skipped: tuple[str, ...]
    groups: tuple[NearDuplicateGroup, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "threshold": self.threshold,
            "shingle_size": self.shingle_size,
            "scanned": self.scanned,
            "text_blobs": self.text_blobs,
            "skipped": list(self.skipped),
            "groups": [{"digests": list(g.digests), "similarity": g.similarity} for g in self.groups],
        }


def _list_blob_digests(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return sorted(path.name for path in root.glob("*/*") if _is_blob_path(path))


def _is_envelope(data: bytes) -> bool:
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return False
    if text.startswith(f"{TOKEN_PREFIX}."):
        return text.count(".") == 3
    return text.startswith(f"{WRAP_PREFIX}.") and text.count(".") == 2


def _features(data: bytes) -> Optional[_Features]:
    """Return normalized (word shingles, words), or ``None`` for skipped blobs."""

    if _is_envelope(data):
        return None
    try:
        words = tuple(data.decode("utf-8").casefold().split())
    except UnicodeDecodeError:
        return None
    if len(words) <= NEAR_DUPLICATE_SHINGLE_SIZE:
        return (frozenset({words}) if words else frozenset()), words
    shingles = frozenset(
        words[i : i + NEAR_DUPLICATE_SHINGLE_SIZE]
        for i in range(len(words) - NEAR_DUPLICATE_SHINGLE_SIZE + 1)
    )
    return shingles, words


def _word_distance(left: tuple[str, ...], right: tuple[str, ...]) -> int:
    previous = list(range(len(right) + 1))
    for i, word in enumerate(left, 1):
        current = [i]
        for j, other in enumerate(right, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (word != other)))
        previous = current
    return previous[-1]


def _similarity(left: _Features, right: _Features) -> float:
    """Max of word-shingle Jaccard and smoothed word-edit similarity."""

    left_shingles, left_words = left
    right_shingles, right_words = right
    if not left_words or not right_words:
        return 0.0
    union = left_shingles | right_shingles
    jaccard = 1.0 if not union else len(left_shingles & right_shingles) / len(union)
    longest = max(len(left_words), len(right_words))
    return max(jaccard, 1.0 - _word_distance(left_words, right_words) / (longest + _EDIT_SMOOTHING))


def find_near_duplicates(
    root: Path, *, threshold: float = NEAR_DUPLICATE_DEFAULT_THRESHOLD
) -> NearDuplicateReport:
    """Group near-duplicate text blobs under ``root`` without writing anything.

    Raising ``threshold`` can only shrink the reported set: an edge kept at a
    higher threshold is also kept at every lower one, so groups only split.
    """

    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise ValueError("threshold must be a number between 0 and 1")
    if not math.isfinite(threshold) or not 0.0 <= float(threshold) <= 1.0:
        raise ValueError("threshold must be a finite number between 0 and 1")
    threshold = float(threshold)
    root = Path(root)
    digests = _list_blob_digests(root)
    features: dict[str, _Features] = {}
    skipped: list[str] = []
    for digest in digests:
        try:
            feature = _features((root / digest[:2] / digest).read_bytes())
        except OSError:
            feature = None
        if feature is None:
            skipped.append(digest)
        else:
            features[digest] = feature
    ids = list(features)
    parent = {digest: digest for digest in ids}

    def find(digest: str) -> str:
        while parent[digest] != digest:
            parent[digest] = parent[parent[digest]]
            digest = parent[digest]
        return digest

    for pos, left in enumerate(ids):
        for right in ids[pos + 1 :]:
            if _similarity(features[left], features[right]) >= threshold:
                a, b = find(left), find(right)
                if a != b:
                    parent[max(a, b)] = min(a, b)
    components: dict[str, set[str]] = {}
    for digest in ids:
        components.setdefault(find(digest), set()).add(digest)
    groups: list[NearDuplicateGroup] = []
    for members in components.values():
        if len(members) < 2:
            continue
        ordered = sorted(members)
        lowest = min(
            _similarity(features[left], features[right])
            for i, left in enumerate(ordered) for right in ordered[i + 1 :]
        )
        groups.append(NearDuplicateGroup(tuple(ordered), lowest))
    groups.sort(key=lambda group: group.digests)
    return NearDuplicateReport(
        threshold, NEAR_DUPLICATE_SHINGLE_SIZE, len(digests),
        len(features), tuple(skipped), tuple(groups),
    )


class BlobReferencedError(RuntimeError):
    """A manual delete named a digest an observation still references."""

    def __init__(self, digest: str, references: int) -> None:
        self.digest = digest
        self.references = references
        super().__init__(
            f"blob {digest[:12]} is still referenced by {references} observation(s); "
            "remove those rows or run 'janus blob gc' instead"
        )


@dataclass(frozen=True)
class BlobGcResult:
    """Outcome of one GC pass.

    ``deleted``/``bytes_freed`` count what actually changed on disk; a dry run
    reports the same candidates in ``would_delete``/``would_free`` and leaves
    the first pair at zero, so the two runs cannot be confused.
    """

    scanned: int
    kept: int
    skipped: int
    vanished: int
    deleted: int
    bytes_freed: int
    would_delete: int
    would_free: int
    dry_run: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _size(path: Path) -> Optional[int]:
    """Return the file size, or ``None`` if the file vanished mid-scan."""

    try:
        return path.stat().st_size
    except OSError:
        return None


def _is_digest(name: str) -> bool:
    r"""True only for a name ``path()`` can address.

    End-anchored (``\Z``): ``$`` also matches before a trailing newline, which
    let a file named ``<64 hex>\n`` be listed as a blob and then rejected by
    ``path()`` (#640).
    """

    return _DIGEST.fullmatch(name) is not None


def _is_blob_path(path: Path) -> bool:
    return (
        path.is_file()
        and _is_digest(path.name)
        and path.parent.name == path.name[:2]
    )


def _blob_path(root: Path, digest: str) -> Path:
    """Resolve ``digest`` under ``root``, refusing anything that is not a digest.

    A digest is an address, not a path (#610): ``../x``, an embedded slash, an
    empty string or an uppercase digest would otherwise be joined onto ``root``
    and read or delete a file outside it. Content-addressed callers only pass 64
    lowercase hex characters, so anything else is a ``ValueError`` raised before
    any disk access.
    """

    if _DIGEST.fullmatch(digest) is None:
        raise ValueError(f"invalid blob digest {digest!r}: expected ^[0-9a-f]{{64}}$")
    return root / digest[:2] / digest


def _write_atomically(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` without exposing a partial file."""

    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(payload)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


@dataclass(frozen=True)
class BlobEncryptionStatus:
    """Deterministic summary of the blobs under one root."""

    total: int
    sealed: int
    plaintext: int
    by_key_id: dict[str, int]

    def as_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "sealed": self.sealed,
            "plaintext": self.plaintext,
            "by_key_id": dict(sorted(self.by_key_id.items())),
        }


@dataclass(frozen=True)
class RotationReport:
    """Result of re-wrapping every sealed blob under the active key."""

    scanned: int
    rotated: int
    plaintext: int
    by_key_id: dict[str, int]

    def as_dict(self) -> dict[str, object]:
        return {
            "scanned": self.scanned,
            "rotated": self.rotated,
            "plaintext": self.plaintext,
            "by_key_id": dict(sorted(self.by_key_id.items())),
        }


class LocalBlobStore:
    """Content-addressed storage for raw source documents.

    Identical bytes share one file. ``gc`` only deletes blobs that no
    observation references through ``raw_hash`` and no transcript references
    through ``blob_hash``, so deleting one observation cannot orphan a blob
    still used by another.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = self.path(digest)
        if path.exists() and self.verify(digest):
            return digest
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomically(path, data)
        return digest

    def put_json(self, value: Any) -> str:
        canonical = json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
        return self.put(canonical)

    def get(self, digest: str) -> bytes:
        return self.path(digest).read_bytes()

    def get_json(self, digest: str) -> Any:
        return json.loads(self.get(digest).decode("utf-8"))

    def path(self, digest: str) -> Path:
        return _blob_path(self.root, digest)

    def verify(self, digest: str) -> bool:
        path = self.path(digest)
        if not path.exists():
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest

    def iter_digests(self) -> list[str]:
        """List blobs by an address ``path()`` accepts (#640)."""

        return _list_blob_digests(self.root)

    def near_duplicates(self, *, threshold: float = NEAR_DUPLICATE_DEFAULT_THRESHOLD) -> NearDuplicateReport:
        """Report near-duplicate text blobs; read-only (see module docstring)."""

        return find_near_duplicates(self.root, threshold=threshold)

    def metrics(self) -> dict[str, int]:
        blobs = 0
        size = 0
        for digest in self.iter_digests():
            length = _size(self.path(digest))
            if length is None:
                continue
            blobs += 1
            size += length
        return {"blobs": blobs, "bytes": size}

    def referenced_digests(self, store: JanusStore) -> set[str]:
        """Digests kept by GC: observations plus transcript documents."""

        rows = store.connection.execute(
            "SELECT DISTINCT raw_hash FROM observation WHERE raw_hash <> ''"
        ).fetchall()
        referenced = {str(row["raw_hash"]) for row in rows}
        transcripts = store.connection.execute(
            "SELECT DISTINCT blob_hash FROM transcript WHERE blob_hash <> ''"
        ).fetchall()
        referenced.update(str(row["blob_hash"]) for row in transcripts)
        return referenced

    def gc(
        self,
        store: JanusStore,
        *,
        dry_run: bool = False,
        now: Optional[datetime] = None,
        grace: timedelta = BLOB_GC_GRACE,
    ) -> BlobGcResult:
        """Delete unreferenced blobs, leaving recent writes and vanished files.

        ``now`` is injectable so tests do not depend on the host clock; it must
        be timezone-aware. A blob is skipped when it was modified less than
        ``grace`` before ``now``, which covers the window between ``put()`` and
        the observation row that references it.
        """

        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("gc now must be timezone-aware")
        if grace < timedelta(0):
            raise ValueError("gc grace must not be negative")

        referenced = self.referenced_digests(store)
        scanned = kept = skipped = vanished = deleted = bytes_freed = 0
        would_delete = would_free = 0
        for digest in self.iter_digests():
            path = self.path(digest)
            size = _size(path)
            if size is None:
                vanished += 1
                continue
            scanned += 1
            if digest in referenced:
                kept += 1
                continue
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            except OSError:
                vanished += 1
                continue
            if now - modified < grace:
                skipped += 1
                continue
            would_delete += 1
            would_free += size
            if dry_run:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                vanished += 1
                continue
            deleted += 1
            bytes_freed += size
        return BlobGcResult(
            scanned=scanned,
            kept=kept,
            skipped=skipped,
            vanished=vanished,
            deleted=deleted,
            bytes_freed=bytes_freed,
            would_delete=would_delete,
            would_free=would_free,
            dry_run=dry_run,
        )

    def delete(self, digest: str, store: JanusStore) -> Optional[int]:
        """Delete one blob explicitly, refusing while a row still references it."""

        references = store.connection.execute(
            "SELECT COUNT(*) AS n FROM observation WHERE raw_hash = ?", (digest,)
        ).fetchone()["n"]
        if references:
            raise BlobReferencedError(digest, int(references))
        path = self.path(digest)
        size = _size(path)
        if size is None:
            return None
        path.unlink()
        return size


class EncryptedBlobStore:
    """Seal every blob at rest while keeping content addressing by plaintext.

    The path stays ``<root>/<aa>/<sha256(plaintext)>`` so ``raw_hash`` and
    ``raw_uri`` in the store keep pointing at the same document after encryption
    or rotation. The file contents are ``janus1.<key-id>.<nonce>.<ciphertext>``.

    Reads of legacy plaintext files fail closed with :class:`PlaintextBlobError`
    unless the caller explicitly passes ``allow_plaintext=True``; the supported
    migration is :meth:`migrate_plaintext`.
    """

    def __init__(
        self,
        root: Path,
        sealer: Sealer,
        *,
        allow_plaintext: bool = False,
    ) -> None:
        self.root = Path(root)
        self.sealer = sealer
        self.allow_plaintext = allow_plaintext
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, digest: str) -> Path:
        return _blob_path(self.root, digest)

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = self.path(digest)
        if path.exists():
            raw = path.read_bytes()
            if not self.sealer.is_sealed(raw):
                # A legacy plaintext blob with this digest must not stay in
                # clear text just because put() found it already on disk.
                sealed = self.sealer.seal(
                    raw, context=self._context(digest)
                ).encode("ascii")
                self._write(path, sealed)
            return digest
        sealed = self.sealer.seal(data, context=self._context(digest)).encode("ascii")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write(path, sealed)
        return digest

    def put_json(self, value: Any) -> str:
        canonical = json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
        return self.put(canonical)

    def get(self, digest: str) -> bytes:
        raw = self.path(digest).read_bytes()
        if self.sealer.is_sealed(raw):
            return self.sealer.unseal(raw.decode("ascii"), context=self._context(digest))
        if self.allow_plaintext:
            return raw
        raise PlaintextBlobError(
            f"blob {digest[:12]} is not sealed; run 'janus keys migrate' "
            "to encrypt existing blobs before reading them"
        )

    def get_json(self, digest: str) -> Any:
        return json.loads(self.get(digest).decode("utf-8"))

    def is_sealed(self, digest: str) -> bool:
        return self.sealer.is_sealed(self.path(digest).read_bytes())

    def verify(self, digest: str) -> bool:
        """Check the plaintext digest, decrypting a sealed blob when needed."""

        try:
            return hashlib.sha256(self.get(digest)).hexdigest() == digest
        except (OSError, PlaintextBlobError):
            return False

    def iter_digests(self) -> list[str]:
        return [digest for digest, _path in self._iter_blobs()]

    def metrics(self) -> dict[str, int]:
        blobs = 0
        size = 0
        for digest in self.iter_digests():
            length = _size(self.path(digest))
            if length is None:
                continue
            blobs += 1
            size += length
        return {"blobs": blobs, "bytes": size}

    def gc(self, store: JanusStore, *, dry_run: bool = False) -> BlobGcResult:
        """Reuse the plaintext GC: it only looks at digests and references."""

        return LocalBlobStore(self.root).gc(store, dry_run=dry_run)

    def delete(self, digest: str, store: JanusStore) -> Optional[int]:
        return LocalBlobStore(self.root).delete(digest, store)

    def status(self) -> BlobEncryptionStatus:
        total = sealed = plaintext = 0
        by_key_id: dict[str, int] = {}
        for _digest, path in self._iter_blobs():
            total += 1
            raw = path.read_bytes()
            if not self.sealer.is_sealed(raw):
                plaintext += 1
                continue
            sealed += 1
            key_id = self.sealer.key_id_of(raw.decode("ascii"))
            by_key_id[key_id] = by_key_id.get(key_id, 0) + 1
        return BlobEncryptionStatus(
            total=total,
            sealed=sealed,
            plaintext=plaintext,
            by_key_id=dict(sorted(by_key_id.items())),
        )

    def migrate_plaintext(self) -> int:
        """Seal legacy plaintext blobs in place and return how many moved."""

        migrated = 0
        for digest, path in self._iter_blobs():
            raw = path.read_bytes()
            if self.sealer.is_sealed(raw):
                continue
            sealed = self.sealer.seal(raw, context=self._context(digest)).encode("ascii")
            self._write(path, sealed)
            migrated += 1
        return migrated

    def rotate(self) -> RotationReport:
        """Re-wrap every sealed blob under the active key."""

        scanned = rotated = plaintext = 0
        by_key_id: dict[str, int] = {}
        for digest, path in self._iter_blobs():
            raw = path.read_bytes()
            if not self.sealer.is_sealed(raw):
                plaintext += 1
                continue
            scanned += 1
            token = raw.decode("ascii")
            key_id = self.sealer.key_id_of(token)
            if key_id != self.sealer.active_key_id:
                token = self.sealer.rotate(token, context=self._context(digest))
                self._write(path, token.encode("ascii"))
                rotated += 1
                key_id = self.sealer.key_id_of(token)
            by_key_id[key_id] = by_key_id.get(key_id, 0) + 1
        return RotationReport(
            scanned=scanned,
            rotated=rotated,
            plaintext=plaintext,
            by_key_id=dict(sorted(by_key_id.items())),
        )

    def _iter_blobs(self) -> Iterator[tuple[str, Path]]:
        for path in sorted(self.root.glob("*/*")):
            if not path.is_file() or not _is_digest(path.name):
                continue
            if path.parent.name != path.name[:2]:
                continue
            yield path.name, path

    def _context(self, digest: str) -> str:
        return f"blob:{digest}"

    @staticmethod
    def _write(path: Path, payload: bytes) -> None:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()


__all__ = [
    "BLOB_GC_GRACE",
    "NEAR_DUPLICATE_DEFAULT_THRESHOLD",
    "NEAR_DUPLICATE_SHINGLE_SIZE",
    "BlobEncryptionStatus",
    "BlobGcResult",
    "BlobReferencedError",
    "EncryptedBlobStore",
    "LocalBlobStore",
    "NearDuplicateGroup",
    "NearDuplicateReport",
    "RotationReport",
    "find_near_duplicates",
]
