"""Scoped team tokens for ``janus serve`` (#153), part 1: identity and scope.

The single ``JANUS_API_TOKEN`` remains the local default: one shared secret that
either opens every route or none. That secret cannot say who called, and it
cannot keep a caller away from a route it was not given. This module starts the
smallest honest team mode on the same HTTP surface:

* a token maps to a named ``TokenScope`` (``read`` / ``write`` / ``admin``), and
  only the sha256 of the token is kept after construction;
* an empty, ambiguous or malformed token table is a named startup error, so an
  operator typo cannot fall back to open access;
* a token shorter than ``MIN_TOKEN_LENGTH`` characters is refused by name,
  because a short secret is guessable and this mode is only as good as its keys.

Nothing here is a transport or a user directory: the operator supplies tokens in
a local config file and the server binds to localhost by default.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

SCOPES = ("read", "write", "admin")
MIN_TOKEN_LENGTH = 32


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
    """One caller: a name and the scopes it was granted."""

    token_id: str
    scopes: TokenScope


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
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.required = required

    def headers(self) -> dict[str, str]:
        if self.status == 401:
            return {"WWW-Authenticate": 'Bearer realm="janus"'}
        if self.status == 403:
            return {
                "WWW-Authenticate": (
                    f'Bearer error="insufficient_scope", scope="{self.required}"'
                )
            }
        return {}


class TeamAuth:
    """Token table with scopes; only the sha256 of each token is retained."""

    def __init__(self, tokens: Mapping[str, TokenRecord]) -> None:
        if not tokens:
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

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "TeamAuth":
        """Build from ``{"tokens": {token_id: {"token", "scopes"}}}``.

        Every malformed entry names its token id, and an absent or empty table is
        a startup error rather than an open server.
        """

        if not isinstance(config, Mapping):
            raise ValueError("team token config must be a JSON object")
        entries = config.get("tokens", config)
        if not isinstance(entries, Mapping):
            raise ValueError("'tokens' must be an object keyed by token id")
        if not entries:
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
            tokens[raw] = TokenRecord(token_id=token_id, scopes=scopes)
        return cls(tokens)

    def authorize(
        self, headers: Mapping[str, str], *, required: str = "read"
    ) -> Principal:
        """Return the caller or raise :class:`AuthError`."""

        if required not in SCOPES:
            raise ValueError(f"required scope must be one of {', '.join(SCOPES)}")
        supplied = headers.get("Authorization") if hasattr(headers, "get") else None
        if not supplied:
            raise AuthError(401, "missing_token")
        parts = supplied.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise AuthError(401, "malformed_token")
        digest = hashlib.sha256(parts[1].encode("utf-8")).hexdigest()
        record = self._records.get(digest)
        if record is None:
            raise AuthError(401, "unknown_token")
        if not record.scopes.allows(required):
            raise AuthError(403, "insufficient_scope", required=required)
        return Principal(token_id=record.token_id, scopes=record.scopes)
