"""Scoped team tokens, per-token rate limits and denial audit for ``janus serve`` (#153).

The single ``JANUS_API_TOKEN`` remains the local default: one shared secret that
either opens every route or none. That secret cannot say who called, cannot stop
one caller from starving the others, and records nothing when it says no. This
module adds the smallest honest team mode on top of the same HTTP surface:

* a token maps to a named ``TokenScope`` (``read`` / ``write`` / ``admin``),
  and only the sha256 of the token is kept after construction;
* each token gets its own sliding-window counter, so one caller cannot spend
  another caller's budget;
* every denial appends one JSON line carrying the caller's token id (or a
  salted HMAC prefix when the token is unknown), the route and the reason —
  never the token itself;
* the audit is bounded: the newest ``AUDIT_RING_SIZE`` lines stay in memory and
  the JSONL file rotates at ``AUDIT_MAX_BYTES``, so a refusal flood cannot grow
  it without limit.

Nothing here is a transport or a user directory: the operator supplies tokens in
a local config file, the server binds to localhost by default, and an empty token
table refuses to start instead of falling back to open access.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, NoReturn, Optional

SCOPES = ("read", "write", "admin")
WINDOW_SECONDS = 60.0
DEFAULT_RATE_LIMIT_PER_MIN = 60
MIN_TOKEN_LENGTH = 32
AUDIT_RING_SIZE = 1000
AUDIT_MAX_BYTES = 1024 * 1024
UNKNOWN_TOKEN_BUCKET_CAPACITY = 100
UNKNOWN_TOKEN_BUCKET_REFILL_PER_SECOND = 10.0


@dataclass(frozen=True)
class TokenScope:
    """What a caller may do; ``admin`` implies ``read`` and ``write``."""

    read: bool = False
    write: bool = False
    admin: bool = False

    @classmethod
    def parse(cls, values: Iterable[str]) -> "TokenScope":
        if isinstance(values, (str, bytes)):
            raise ValueError("scopes must be a list of scope names, not a string")
        if isinstance(values, Mapping):
            raise ValueError("scopes must be a list of scope names, not a mapping")
        try:
            names = [str(value) for value in values]
        except TypeError as exc:
            raise ValueError(
                "scopes must be a list of scope names, not "
                f"{type(values).__name__}"
            ) from exc
        if not names:
            raise ValueError(
                "scopes must name at least one of " + ", ".join(SCOPES)
            )
        unknown = sorted(set(names) - set(SCOPES))
        if unknown:
            raise ValueError("unknown scope(s): " + ", ".join(unknown))
        return cls(
            read="read" in names,
            write="write" in names,
            admin="admin" in names,
        )

    def allows(self, required: str) -> bool:
        if required not in SCOPES:
            raise ValueError(f"required scope must be one of {', '.join(SCOPES)}")
        if self.admin:
            return True
        return bool(getattr(self, required))


@dataclass(frozen=True)
class TokenRecord:
    """One caller: a name, its scopes and its per-minute budget."""

    token_id: str
    scopes: TokenScope
    rate_limit_per_min: int = DEFAULT_RATE_LIMIT_PER_MIN

    def __post_init__(self) -> None:
        if (
            isinstance(self.rate_limit_per_min, bool)
            or not isinstance(self.rate_limit_per_min, int)
            or self.rate_limit_per_min < 1
        ):
            raise ValueError(
                f"token {self.token_id!r} rate_limit_per_min must be an integer >= 1"
            )


@dataclass(frozen=True)
class Principal:
    """Who made an authorized call; ``token_id`` and its scopes are the whole record."""

    token_id: str
    scopes: TokenScope


class AuthError(Exception):
    """A refusal that carries the HTTP status, reason and headers to send."""

    def __init__(
        self,
        status: int,
        reason: str,
        *,
        required: Optional[str] = None,
        retry_after: Optional[int] = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.required = required
        self.retry_after = retry_after

    def headers(self) -> dict[str, str]:
        if self.status == 401:
            return {"WWW-Authenticate": 'Bearer realm="janus"'}
        if self.status == 403:
            return {
                "WWW-Authenticate": (
                    f'Bearer error="insufficient_scope", scope="{self.required}"'
                )
            }
        if self.status == 429 and self.retry_after is not None:
            return {"Retry-After": str(max(1, self.retry_after))}
        return {}


class DenialAudit:
    """Bounded JSONL of refusals; ``path=None`` keeps lines in memory only.

    A line is ``{"at", "event", "token_id", "token_hash_prefix", "route",
    "reason", "status"}``. ``token_id`` names a caller whose token matched the
    table; an unknown or malformed token has no id, so it gets the first eight
    hex characters of an HMAC keyed by a per-process random salt instead. That
    prefix cannot be recomputed from the token alone, so the log cannot be used
    to confirm a guessed secret. Neither field ever holds the token itself.

    The in-memory ring keeps the newest ``AUDIT_RING_SIZE`` lines, and the file
    is replaced by ``<name>.1`` once appending would cross ``AUDIT_MAX_BYTES``;
    the audit therefore has a fixed ceiling instead of growing without limit.
    """

    def __init__(self, path: Optional[Path | str] = None) -> None:
        self.path: Optional[Path] = Path(path) if path is not None else None
        self._lines: deque[dict[str, Any]] = deque(maxlen=AUDIT_RING_SIZE)
        self._salt = os.urandom(32)
        self._lock = threading.Lock()

    def prefix(self, supplied: Optional[str]) -> str:
        """A salted HMAC prefix for a token that is not in the table."""

        if not supplied:
            return ""
        digest = hmac.new(
            self._salt, supplied.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return digest[:8]

    def record(
        self,
        *,
        token_id: str = "",
        token_hash_prefix: str = "",
        route: str,
        reason: str,
        status: int,
    ) -> dict[str, Any]:
        line = {
            "at": datetime.now(timezone.utc).isoformat(),
            "event": "denied",
            "token_id": token_id,
            "token_hash_prefix": token_hash_prefix,
            "route": route,
            "reason": reason,
            "status": status,
        }
        payload = json.dumps(line, sort_keys=True) + "\n"
        with self._lock:
            self._lines.append(line)
            if self.path is not None:
                self._append(payload)
        return line

    def _append(self, payload: str) -> None:
        if self.path is None:  # pragma: no cover - callers check the path first
            raise RuntimeError("audit log has no path")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if (
            self.path.exists()
            and self.path.stat().st_size + len(payload.encode("utf-8"))
            > AUDIT_MAX_BYTES
        ):
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        handle = os.open(
            self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        try:
            os.fchmod(handle, 0o600)
            os.write(handle, payload.encode("utf-8"))
        finally:
            os.close(handle)

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(line) for line in self._lines]


class TokenBucket:
    """A refilling budget for refusals whose token never matched the table.

    Unparsed or unknown tokens have no per-token counter to charge, so they share
    one process-wide bucket: ``capacity`` attempts may burst, then ``refill``
    tokens per second come back. An empty bucket answers ``429`` with
    ``Retry-After`` instead of ``401``, which makes guessing a token cost time
    without ever confirming whether a guess was right.
    """

    def __init__(
        self,
        capacity: int,
        refill_per_second: float,
        clock: Callable[[], float],
    ) -> None:
        self._capacity = float(capacity)
        self._refill = float(refill_per_second)
        self._clock = clock
        self._tokens = float(capacity)
        self._updated = clock()

    def consume(self) -> Optional[int]:
        """Spend one token; return ``Retry-After`` seconds when none is left."""

        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._refill)
        self._updated = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return None
        return max(1, math.ceil((1.0 - self._tokens) / self._refill))


class TeamAuth:
    """Token table with scopes, per-token rate limits and a denial audit."""

    def __init__(
        self,
        tokens: Mapping[str, TokenRecord],
        *,
        audit: Optional[DenialAudit] = None,
        clock: Callable[[], float] = time.monotonic,
        oidc: Optional[Any] = None,
    ) -> None:
        if not tokens and oidc is None:
            raise ValueError("no team tokens configured; refusing to start")
        records: dict[str, TokenRecord] = {}
        seen_ids: set[str] = set()
        for raw, record in tokens.items():
            if not isinstance(raw, str) or not raw:
                raise ValueError(
                    f"token for {record.token_id!r} must be a non-empty string"
                )
            if not record.token_id:
                raise ValueError("token_id must not be empty")
            if len(raw) < MIN_TOKEN_LENGTH:
                raise ValueError(
                    f"token for {record.token_id!r} must be at least "
                    f"{MIN_TOKEN_LENGTH} characters"
                )
            if record.token_id in seen_ids:
                raise ValueError(
                    f"duplicate token_id {record.token_id!r}; each caller needs its own"
                )
            seen_ids.add(record.token_id)
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            if digest in records:
                raise ValueError(
                    f"duplicate token for {record.token_id!r}; each caller needs its own"
                )
            records[digest] = record
        self._records = records
        # Keyed by digest, not token_id: two entries that declare the same id
        # would otherwise share one deque and one budget.
        self._windows: dict[str, deque[float]] = {
            digest: deque() for digest in records
        }
        # OIDC subjects are not provisioned, so their windows are created on
        # first use. Keyed by subject, not by token, so a reissued JWT shares
        # the caller's budget.
        self._oidc_windows: dict[str, deque[float]] = {}
        self.oidc = oidc
        self._lock = threading.Lock()
        self.audit = audit if audit is not None else DenialAudit()
        self._clock = clock
        self._unknown_bucket = TokenBucket(
            UNKNOWN_TOKEN_BUCKET_CAPACITY,
            UNKNOWN_TOKEN_BUCKET_REFILL_PER_SECOND,
            clock,
        )

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any],
        *,
        audit: Optional[DenialAudit] = None,
        clock: Callable[[], float] = time.monotonic,
        oidc_clock: Callable[[], float] = time.time,
    ) -> "TeamAuth":
        """Build from ``{"tokens": {token_id: {"token", "scopes", ...}}}``.

        Every malformed entry names its token id, and an absent or empty table is
        a startup error rather than an open server.
        """

        if not isinstance(config, Mapping):
            raise ValueError("team token config must be a JSON object")
        oidc = None
        oidc_raw = config.get("oidc")
        if oidc_raw is not None:
            from .oidc import OIDCVerifier

            try:
                oidc = OIDCVerifier.from_config(oidc_raw, clock=oidc_clock)
            except ValueError as exc:
                raise ValueError(f"oidc: {exc}") from exc
        if "tokens" in config:
            entries = config.get("tokens")
        elif oidc is not None:
            entries = {}
        else:
            entries = config
        if not isinstance(entries, Mapping):
            raise ValueError("'tokens' must be an object keyed by token id")
        if not entries and oidc is None:
            raise ValueError("no team tokens configured; refusing to start")
        tokens: dict[str, TokenRecord] = {}
        secret_owner: dict[str, str] = {}
        for token_id, entry in entries.items():
            if not isinstance(token_id, str) or not token_id:
                raise ValueError("token ids must be non-empty strings")
            if not isinstance(entry, Mapping):
                raise ValueError(f"token {token_id!r} must be an object")
            missing = sorted(
                field for field in ("token", "scopes") if field not in entry
            )
            if missing:
                raise ValueError(
                    f"token {token_id!r} is missing " + ", ".join(missing)
                )
            try:
                scopes = TokenScope.parse(entry["scopes"])
            except ValueError as exc:
                raise ValueError(f"token {token_id!r}: {exc}") from exc
            limit = entry.get("rate_limit_per_min", DEFAULT_RATE_LIMIT_PER_MIN)
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise ValueError(
                    f"token {token_id!r} rate_limit_per_min must be an integer >= 1"
                )
            raw = entry["token"]
            if not isinstance(raw, str) or not raw:
                raise ValueError(f"token {token_id!r} token must be a non-empty string")
            if len(raw) < MIN_TOKEN_LENGTH:
                raise ValueError(
                    f"token {token_id!r} must be at least {MIN_TOKEN_LENGTH} "
                    f"characters (got {len(raw)})"
                )
            first = secret_owner.setdefault(raw, token_id)
            if first != token_id:
                raise ValueError(
                    f"tokens {first!r} and {token_id!r} share one token; "
                    "each caller needs its own"
                )
            tokens[raw] = TokenRecord(
                token_id=token_id, scopes=scopes, rate_limit_per_min=limit
            )
        return cls(tokens, audit=audit, clock=clock, oidc=oidc)

    def _deny(
        self,
        status: int,
        reason: str,
        *,
        route: str,
        supplied: Optional[str],
        required: Optional[str] = None,
        retry_after: Optional[int] = None,
        record: Optional[TokenRecord] = None,
    ) -> AuthError:
        # A known caller is named by its id; an unknown token is named only by a
        # salted HMAC prefix, never by a hash the token alone can reproduce.
        token_id = record.token_id if record is not None else ""
        prefix = "" if record is not None else self.audit.prefix(supplied)
        self.audit.record(
            token_id=token_id,
            token_hash_prefix=prefix,
            route=route,
            reason=reason,
            status=status,
        )
        return AuthError(
            status, reason, required=required, retry_after=retry_after
        )

    def _refuse_unresolved(
        self,
        reason: str,
        *,
        route: str,
        supplied: Optional[str],
        required: Optional[str],
    ) -> NoReturn:
        """Refuse a token that never resolved, charging one shared bucket.

        Raises rather than returns so ``authorize`` reads as one straight line.
        """

        with self._lock:
            retry_after = self._unknown_bucket.consume()
        if retry_after is None:
            raise self._deny(
                401, reason, route=route, supplied=supplied, required=required
            )
        raise self._deny(
            429,
            "rate_limited",
            route=route,
            supplied=supplied,
            required=required,
            retry_after=retry_after,
        )

    def _check_rate(self, digest: str, record: TokenRecord) -> Optional[int]:
        now = self._clock()
        window = self._windows[digest]
        while window and window[0] <= now - WINDOW_SECONDS:
            window.popleft()
        if len(window) >= record.rate_limit_per_min:
            retry_after = math.ceil(window[0] + WINDOW_SECONDS - now)
            return max(1, retry_after)
        window.append(now)
        return None

    def _check_oidc_rate(self, subject: str) -> Optional[int]:
        """One sliding window per OIDC subject, at the default budget."""

        now = self._clock()
        window = self._oidc_windows.setdefault(subject, deque())
        while window and window[0] <= now - WINDOW_SECONDS:
            window.popleft()
        if len(window) >= DEFAULT_RATE_LIMIT_PER_MIN:
            retry_after = math.ceil(window[0] + WINDOW_SECONDS - now)
            return max(1, retry_after)
        window.append(now)
        return None

    def authorize(
        self,
        headers: Mapping[str, str],
        *,
        required: str = "read",
        route: str = "/",
    ) -> Principal:
        """Return the caller or raise :class:`AuthError`; every refusal is audited."""

        if required not in SCOPES:
            raise ValueError(f"required scope must be one of {', '.join(SCOPES)}")
        supplied = headers.get("Authorization") if hasattr(headers, "get") else None
        if not supplied:
            self._refuse_unresolved(
                "missing_token", route=route, supplied=None, required=required
            )
        parts = supplied.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            self._refuse_unresolved(
                "malformed_token", route=route, supplied=None, required=required
            )
        token = parts[1]
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        record = self._records.get(digest)
        if record is None and self.oidc is not None:
            try:
                principal = self.oidc.verify(token)
            except AuthError as exc:
                if exc.status == 403:
                    raise self._deny(
                        403,
                        exc.reason,
                        route=route,
                        supplied=token,
                        required=required,
                    ) from exc
                self._refuse_unresolved(
                    exc.reason, route=route, supplied=token, required=required
                )
            if not principal.scopes.allows(required):
                raise self._deny(
                    403,
                    "insufficient_scope",
                    route=route,
                    supplied=token,
                    required=required,
                )
            with self._lock:
                retry_after = self._check_oidc_rate(principal.token_id)
            if retry_after is not None:
                raise self._deny(
                    429,
                    "rate_limited",
                    route=route,
                    supplied=token,
                    required=required,
                    retry_after=retry_after,
                )
            return principal
        if record is None:
            self._refuse_unresolved(
                "unknown_token", route=route, supplied=token, required=required
            )
        if not record.scopes.allows(required):
            raise self._deny(
                403,
                "insufficient_scope",
                route=route,
                supplied=token,
                required=required,
                record=record,
            )
        with self._lock:
            retry_after = self._check_rate(digest, record)
        if retry_after is not None:
            raise self._deny(
                429,
                "rate_limited",
                route=route,
                supplied=token,
                required=required,
                retry_after=retry_after,
                record=record,
            )
        return Principal(token_id=record.token_id, scopes=record.scopes)
