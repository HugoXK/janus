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

# A max-age far beyond any realistic cache lifetime is malformed. Bound the
# digit count before int() so a remote header cannot hit its conversion limit.
_MAX_AGE_DIGITS = 10


@dataclass(frozen=True)
class CachePolicy:
    """The freshness directives understood from one ``Cache-Control`` header."""

    max_age: Optional[int] = None
    no_store: bool = False


def parse_cache_control(header: Optional[str]) -> CachePolicy:
    """Parse the directives the RSS cache honours, case-insensitively.

    Unknown directives and malformed ``max-age`` values are ignored; the latter
    leaves ``max_age`` unset so the cache keeps its global TTL fallback.
    ``no-store`` and ``no-cache`` are presence flags, including the quoted-value
    forms HTTP allows. ``no-cache`` becomes ``max_age=0`` because the stored
    validators still need to be revalidated on every fetch.
    """

    max_age: Optional[int] = None
    no_cache = False
    no_store = False
    for raw in (header or "").split(","):
        name, _, value = raw.strip().partition("=")
        name = name.strip().lower()
        if name == "no-store":
            no_store = True
        elif name == "no-cache":
            no_cache = True
        elif name == "max-age":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1].strip()
            if value.isascii() and value.isdigit() and len(value) <= _MAX_AGE_DIGITS:
                max_age = int(value)
    # ``no-cache`` is stored as an immediately stale entry: the validators stay
    # available for revalidation, but a fresh hit can never be served.
    if no_cache:
        max_age = 0
    return CachePolicy(max_age=max_age, no_store=no_store)


@dataclass(frozen=True)
class CacheEntry:
    """A cached body together with its validators and freshness policy."""

    value: Any
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    max_age: Optional[int] = None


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
            max_age = payload.get("max_age")
            if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age < 0:
                max_age = None
            return CacheEntry(
                value=payload.get("value"),
                etag=payload.get("etag"),
                last_modified=payload.get("last_modified"),
                max_age=max_age,
            )
        # A file written before validators existed: body only, still usable.
        return CacheEntry(value=payload)

    def get(self, key: str) -> Optional[Any]:
        """Return the body only while it is fresh; ``None`` means "refetch"."""

        entry = self._read(key)
        if entry is None:
            return None
        if entry.max_age is None:
            if not self._fresh(self._path(key)):
                return None
        elif time.time() - self._path(key).stat().st_mtime >= entry.max_age:
            return None
        return entry.value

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
        cache_control: Optional[str] = None,
    ) -> None:
        policy = parse_cache_control(cache_control)
        if policy.no_store:
            self.delete(key)
            return
        payload = {
            _ENVELOPE: 1,
            "value": value,
            "etag": etag,
            "last_modified": last_modified,
            "max_age": policy.max_age,
        }
        self._path(key).write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def touch(self, key: str) -> None:
        """Refresh the freshness stamp without rewriting the stored body."""

        path = self._path(key)
        if path.exists():
            os.utime(path, None)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)
