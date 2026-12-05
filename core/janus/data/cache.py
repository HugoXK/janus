from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

# Marks the validator-bearing envelope written by ``set``. Files written by the
# older cache are a bare JSON value and stay readable; the marker is what makes
# "a payload that happens to be a dict" unambiguous.
_ENVELOPE = "__janus_http_cache__"


@dataclass(frozen=True)
class CacheEntry:
    """A cached body together with the validators the server gave for it."""

    value: Any
    etag: Optional[str] = None
    last_modified: Optional[str] = None


class HttpCache:
    """A tiny file-backed JSON cache for HTTP responses.

    The cache is intentionally boring: one file per URL, a TTL, and no
    cross-process locking. It is enough for a local-first research tool and can
    be replaced by a database-backed cache later.

    Validators (``ETag`` / ``Last-Modified``) are stored beside the body and
    stay readable *after* the TTL expires: revalidation is the point of keeping
    them, so ``entry`` ignores the TTL while ``get`` does not.
    """

    def __init__(self, root: Path, ttl_seconds: int = 86400) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.root / f"{digest}.json"

    def _fresh(self, path: Path) -> bool:
        return time.time() - path.stat().st_mtime <= self.ttl_seconds

    def _read(self, key: str) -> Optional[CacheEntry]:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if isinstance(payload, dict) and payload.get(_ENVELOPE) == 1:
            return CacheEntry(
                value=payload.get("value"),
                etag=payload.get("etag"),
                last_modified=payload.get("last_modified"),
            )
        # A file written before validators existed: body only, still usable.
        return CacheEntry(value=payload)

    def get(self, key: str) -> Optional[Any]:
        """Return the body only while it is fresh; ``None`` means "refetch"."""

        path = self._path(key)
        if not path.exists() or not self._fresh(path):
            return None
        entry = self._read(key)
        return None if entry is None else entry.value

    def entry(self, key: str) -> Optional[CacheEntry]:
        """Return the stored entry regardless of TTL, for revalidation."""

        return self._read(key)

    def set(
        self,
        key: str,
        value: Any,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> None:
        payload = {
            _ENVELOPE: 1,
            "value": value,
            "etag": etag,
            "last_modified": last_modified,
        }
        self._path(key).write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def touch(self, key: str) -> None:
        """Refresh the freshness stamp without rewriting the stored body."""

        path = self._path(key)
        if path.exists():
            os.utime(path, None)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)
