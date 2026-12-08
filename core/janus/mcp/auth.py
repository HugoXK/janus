"""Scoped authorization, approval, and audit for the MCP surface.

The MCP server is local and single-user, but the process boundary is still a
trust boundary: any client that can speak to the stdio transport can call every
tool. This module makes that boundary explicit:

* every registered tool and resource declares one scope (``read``, ``write``,
  ``admin``); an undeclared name is denied (fail closed);
* a caller is identified by a token that maps to a caller id and a scope set;
  tokens are only stored hashed and never appear in errors, audit rows, or
  tool responses;
* a ``write`` tool never runs on the first call. It creates an approval bound
  to caller, tool, canonical argument hash, and expiry, and runs once after an
  ``admin`` caller approves it;
* denials, approval decisions, and executions are appended to an audit table
  that rejects updates and deletes. Queries are ordered deterministically and
  support ``as_of``.

Writes are disabled unless ``JANUS_MCP_WRITE_APPROVALS=1`` is set. The design
and its limits are recorded in ``docs/adr/0005-mcp-scoped-auth.md``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import logging
import os
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from .ratelimit import RateLimit, TokenBucket, load_rate_limit
from .registry import load_registry

READ = "read"
WRITE = "write"
ADMIN = "admin"
SCOPES = frozenset({READ, WRITE, ADMIN})

#: One scope per MCP tool, derived from the declared registry (#299). A name
#: that is missing from ``janus/mcp/tools/`` is denied at runtime and fails the
#: registry tests at build time.
TOOL_SCOPES: dict[str, str] = load_registry().scopes

#: One scope per MCP resource. A name that is missing here is denied.
RESOURCE_SCOPES: dict[str, str] = {
    "janus://theses": READ,
    "janus://forecasts": READ,
    "janus://calibration": READ,
    "janus://entities": READ,
    "janus://market": READ,
    "janus://sector": READ,
    "janus://sector/{name}": READ,
    "janus://stock": READ,
    "janus://stock/{entity}": READ,
    "janus://provenance": READ,
}

WRITE_TOOLS = frozenset(name for name, scope in TOOL_SCOPES.items() if scope == WRITE)

logger = logging.getLogger(__name__)

#: Rows ``mcp_audit`` may hold before the oldest allowed reads are pruned.
DEFAULT_AUDIT_MAX_ROWS = 50_000
#: Ceiling an operator may raise the retention bound to; above it is a typo.
HARD_MAX_AUDIT_ROWS = 1_000_000

ENV_AUDIT_MAX_ROWS = "JANUS_MCP_AUDIT_MAX_ROWS"


class AuditConfigError(ValueError):
    """``JANUS_MCP_AUDIT_MAX_ROWS`` is not a usable number."""


def load_audit_max_rows(env: Optional[Mapping[str, str]] = None) -> int:
    """Resolve the audit retention bound, refusing ``0`` and ``off``.

    An unlimited audit table is what #496 removes, so neither ``0`` nor ``off``
    is read as "keep everything": the operator who wants a longer window sets a
    number they can defend, up to :data:`HARD_MAX_AUDIT_ROWS`.
    """

    source = os.environ if env is None else env
    raw = source.get(ENV_AUDIT_MAX_ROWS)
    if raw is None or not str(raw).strip():
        return DEFAULT_AUDIT_MAX_ROWS
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise AuditConfigError(
            f"{ENV_AUDIT_MAX_ROWS} must be an integer in 1..{HARD_MAX_AUDIT_ROWS}, "
            f"got {text!r}"
        ) from exc
    if value < 1:
        raise AuditConfigError(
            f"{ENV_AUDIT_MAX_ROWS} must be in 1..{HARD_MAX_AUDIT_ROWS}, got {value}"
        )
    if value > HARD_MAX_AUDIT_ROWS:
        raise AuditConfigError(
            f"{ENV_AUDIT_MAX_ROWS}={value} exceeds the hard ceiling "
            f"{HARD_MAX_AUDIT_ROWS}"
        )
    return value


class AuthorizationError(Exception):
    """A typed, audited denial or approval failure.

    ``code`` is part of the public contract; the message is safe to log and to
    return to the caller. Tokens are never included.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        approval_id: Optional[str] = None,
        argument_hash: Optional[str] = None,
        expires_at: Optional[str] = None,
        extra: Optional[Mapping[str, Any]] = None,
        retry_after_seconds: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.approval_id = approval_id
        self.argument_hash = argument_hash
        self.expires_at = expires_at
        #: Refusal-specific keys a caller can branch on (#497: ``tool``,
        #: ``caller_id``, the replacement approval). Never a token or a hash of
        #: one; the reserved keys above cannot be overwritten from here.
        self.extra = dict(extra or {})
        self.retry_after_seconds = retry_after_seconds

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.approval_id is not None:
            payload["approval_id"] = self.approval_id
        if self.argument_hash is not None:
            payload["argument_hash"] = self.argument_hash
        if self.expires_at is not None:
            payload["expires_at"] = self.expires_at
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        if self.retry_after_seconds is not None:
            payload["retry_after_seconds"] = self.retry_after_seconds
        return payload

    def __str__(self) -> str:  # keep tokens out of tracebacks too
        return f"{self.code}: {self.message}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _require_json_value(value: Any, key: str) -> None:
    """Refuse a value that would not survive a JSON round trip (#594).

    ``default=str`` used to stringify a ``set`` or a ``datetime`` and hash the
    result as if that string had been the caller's argument; ``json.dumps``
    also emitted the non-standard literal ``NaN``. Both let a value that cannot
    round-trip collect an approval, so they are refused here instead. The
    message names the key, never the value.
    """

    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"argument {key!r} is not a finite number")
        return
    if isinstance(value, Mapping):
        for name, item in value.items():
            if not isinstance(name, str):
                raise ValueError(f"argument {key!r} has a non-string key")
            _require_json_value(item, f"{key}.{name}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _require_json_value(item, f"{key}[{index}]")
        return
    raise TypeError(
        f"argument {key!r} is not JSON-serialisable ({type(value).__name__})"
    )


def canonical_argument_hash(tool: str, arguments: Mapping[str, Any]) -> str:
    """Hash the tool name and arguments in a stable, order-independent form.

    ``None`` arguments are dropped so that omitting an optional argument and
    passing ``null`` produce the same request (and therefore the same approval).

    Only JSON-safe values are accepted: a non-JSON value and a non-finite float
    are refused rather than stringified, so an approval hash always names an
    argument list that can be replayed byte for byte (#594).
    """

    normalized = {key: value for key, value in arguments.items() if value is not None}
    for key, value in normalized.items():
        if not isinstance(key, str):
            raise ValueError("argument keys must be strings")
        _require_json_value(value, key)
    canonical = json.dumps(
        {"tool": tool, "arguments": normalized},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _iso(stamp: datetime) -> str:
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


@dataclass(frozen=True)
class Caller:
    id: str
    scopes: frozenset[str]
    expires_at: Optional[datetime] = None


@dataclass(frozen=True)
class Approval:
    id: str
    caller_id: str
    tool: str
    argument_hash: str
    created_at: datetime
    expires_at: datetime
    decision: str
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    executed_at: Optional[datetime] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "caller_id": self.caller_id,
            "tool": self.tool,
            "argument_hash": self.argument_hash,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "decision": self.decision,
            "decided_by": self.decided_by,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "executed_at": self.executed_at.isoformat() if self.executed_at else None,
        }


class TokenRegistry:
    """Token-to-caller mapping loaded from configuration.

    Only SHA-256 digests are kept in memory; the raw token never leaves the
    authenticate call. ``JANUS_MCP_TOKENS`` accepts either ``token`` (hashed on
    load) or a precomputed ``token_sha256``.
    """

    def __init__(self, entries: Sequence[tuple[str, Caller]]) -> None:
        self._entries = tuple(entries)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "TokenRegistry":
        if not isinstance(payload, Mapping):
            raise ValueError("token registry must be an object")
        callers = payload.get("callers", [])
        if not isinstance(callers, list):
            raise ValueError("token registry 'callers' must be a list")
        entries: list[tuple[str, Caller]] = []
        for index, raw in enumerate(callers):
            if not isinstance(raw, Mapping):
                raise ValueError(f"caller #{index} must be an object")
            caller_id = raw.get("id")
            if not isinstance(caller_id, str) or not caller_id.strip():
                raise ValueError(f"caller #{index} needs a non-empty string id")
            token_hash = raw.get("token_sha256")
            token = raw.get("token")
            if token_hash is not None:
                normalized = str(token_hash).strip().lower()
                if len(normalized) != 64:
                    raise ValueError(f"caller {caller_id}: token_sha256 must be 64 hex chars")
            elif token is not None:
                if not str(token):
                    raise ValueError(f"caller {caller_id}: token must not be empty")
                normalized = hash_token(str(token))
            else:
                raise ValueError(f"caller {caller_id}: provide token or token_sha256")
            raw_scopes = raw.get("scopes", [])
            if not isinstance(raw_scopes, list) or not raw_scopes:
                raise ValueError(f"caller {caller_id}: scopes must be a non-empty list")
            scopes = frozenset(str(scope).strip().lower() for scope in raw_scopes)
            unknown = scopes - SCOPES
            if unknown:
                raise ValueError(f"caller {caller_id}: unknown scopes {sorted(unknown)}")
            expires_at: Optional[datetime] = None
            raw_expiry = raw.get("expires_at")
            if raw_expiry:
                expires_at = _parse(str(raw_expiry))
            entries.append((normalized, Caller(caller_id, scopes, expires_at)))
        return cls(entries)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "TokenRegistry":
        source = os.environ if env is None else env
        raw = source.get("JANUS_MCP_TOKENS", "")
        if not raw.strip():
            return cls([])
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("JANUS_MCP_TOKENS is not valid JSON") from exc
        return cls.from_mapping(payload)

    def authenticate(self, token: Optional[str], now: datetime) -> Caller:
        if not token:
            raise AuthorizationError("token_invalid", "missing caller token")
        digest = hash_token(token)
        matched: Optional[Caller] = None
        for token_hash, caller in self._entries:
            if hmac.compare_digest(digest, token_hash):
                matched = caller
        if matched is None:
            raise AuthorizationError("token_invalid", "unknown caller token")
        if matched.expires_at is not None and matched.expires_at <= now:
            raise AuthorizationError(
                "token_expired", f"caller {matched.id} token expired at {_iso(matched.expires_at)}"
            )
        return matched


class AuditLedger:
    """Append-only audit trail with a bounded retention window (#496).

    SQLite triggers still reject ``UPDATE`` and any ``DELETE`` that does not
    carry the prune guard, so the only way a row leaves the table is the prune
    this class runs inside the append transaction. Rows whose decision is not
    ``allowed`` — a denial, an approval decision, an execution — are evidence
    and are never pruned, even when that leaves the table above the cap.
    """

    def __init__(self, store: Any, max_rows: int = DEFAULT_AUDIT_MAX_ROWS) -> None:
        self.store = store
        self.max_rows = max_rows

    def append(
        self,
        *,
        recorded_at: datetime,
        caller_id: str,
        tool: str,
        decision: str,
        code: Optional[str] = None,
        argument_hash: Optional[str] = None,
        approval_id: Optional[str] = None,
        detail: str = "",
    ) -> None:
        with self.store.locked():
            self.store.connection.execute(
                """
                INSERT INTO mcp_audit
                    (recorded_at, caller_id, tool, decision, code,
                     argument_hash, approval_id, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _iso(recorded_at),
                    caller_id,
                    tool,
                    decision,
                    code,
                    argument_hash,
                    approval_id,
                    detail,
                ),
            )
            deleted, remaining = self._prune()
            self.store.connection.commit()
        if deleted:
            logger.info(
                "mcp_audit prune: deleted=%d remaining=%d max=%d",
                deleted,
                remaining,
                self.max_rows,
            )

    def _prune(self) -> tuple[int, int]:
        """Delete the oldest allowed rows until the table is at or below the cap.

        Runs inside the caller's transaction, so the insert and the rows it
        displaced commit or roll back together. Selection is by
        ``(recorded_at, seq)`` — no clock is consulted here — and only
        ``decision = 'allowed'`` rows are candidates. A table that cannot be
        brought under the cap without deleting evidence stays above it.
        """

        connection = self.store.connection
        rows = int(
            connection.execute("SELECT COUNT(*) FROM mcp_audit").fetchone()[0]
        )
        if rows <= self.max_rows:
            return 0, rows
        excess = rows - self.max_rows
        doomed = [
            row[0]
            for row in connection.execute(
                "SELECT seq FROM mcp_audit WHERE decision = ? "
                "ORDER BY recorded_at, seq LIMIT ?",
                ("allowed", excess),
            )
        ]
        deleted = len(doomed)
        if deleted:
            connection.execute(
                "INSERT OR REPLACE INTO mcp_audit_prune_guard (id) VALUES (1)"
            )
            try:
                connection.executemany(
                    "DELETE FROM mcp_audit WHERE seq = ?",
                    [(seq,) for seq in doomed],
                )
            finally:
                connection.execute("DELETE FROM mcp_audit_prune_guard")
            connection.execute(
                "INSERT INTO mcp_audit_meta (key, value) VALUES ('pruned_total', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = "
                "CAST(mcp_audit_meta.value AS INTEGER) "
                "+ CAST(excluded.value AS INTEGER)",
                (str(deleted),),
            )
        return deleted, rows - deleted

    def stats(self) -> dict[str, int]:
        """Return the retention counters, durable across a restart."""

        connection = self.store.connection
        rows = int(connection.execute("SELECT COUNT(*) FROM mcp_audit").fetchone()[0])
        allowed = int(
            connection.execute(
                "SELECT COUNT(*) FROM mcp_audit WHERE decision = ?", ("allowed",)
            ).fetchone()[0]
        )
        row = connection.execute(
            "SELECT value FROM mcp_audit_meta WHERE key = 'pruned_total'"
        ).fetchone()
        return {
            "rows": rows,
            "allowed": allowed,
            "other": rows - allowed,
            "max_rows": self.max_rows,
            "pruned_total": int(row[0]) if row is not None else 0,
        }

    #: ``--decision`` values and the rows each one selects. ``denied`` is the
    #: complement of the two success shapes, so a refusal can never be filtered
    #: out by accident: it is everything that is not an allowed read, a
    #: successful write execution, or an approval.
    DECISION_FILTERS = {
        "allowed": ("decision = ?", ["allowed"]),
        "denied": (
            "decision NOT IN (?, ?, ?)",
            ["allowed", "executed", "approved"],
        ),
    }

    def query(
        self,
        as_of: Optional[datetime] = None,
        limit: Optional[int] = None,
        decision: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        if decision not in (None, "all") and decision not in self.DECISION_FILTERS:
            raise ValueError("decision must be allowed, denied, or all")
        sql = (
            "SELECT seq, recorded_at, caller_id, tool, decision, code, "
            "argument_hash, approval_id, detail FROM mcp_audit"
        )
        params: list[Any] = []
        clauses: list[str] = []
        if as_of is not None:
            clauses.append("recorded_at <= ?")
            params.append(_iso(as_of))
        if decision in self.DECISION_FILTERS:
            clause, values = self.DECISION_FILTERS[decision]
            clauses.append(clause)
            params.extend(values)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY recorded_at ASC, seq ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.store.locked():
            rows = self.store.connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]


def _at_instant(approval: Approval, as_of: datetime) -> Approval:
    """One approval as it stood at ``as_of`` — never with a later decision."""

    decided_later = approval.decided_at is not None and approval.decided_at > as_of
    if not decided_later:
        decided_later = approval.decided_at is None and approval.decision != "pending"
    return replace(
        approval,
        decision="pending" if decided_later else approval.decision,
        decided_by=None if decided_later else approval.decided_by,
        decided_at=None if decided_later else approval.decided_at,
        executed_at=(
            None
            if approval.executed_at is not None and approval.executed_at > as_of
            else approval.executed_at
        ),
    )


class ApprovalLedger:
    """Approval records bound to caller, tool, and canonical argument hash."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def create(
        self,
        *,
        caller_id: str,
        tool: str,
        argument_hash: str,
        now: datetime,
        ttl_seconds: int,
    ) -> Approval:
        approval_id = f"apv-{uuid.uuid4().hex[:16]}"
        expires_at = now + timedelta(seconds=ttl_seconds)
        with self.store.locked():
            self.store.connection.execute(
                """
                INSERT INTO mcp_approval
                    (id, caller_id, tool, argument_hash, created_at, expires_at,
                     decision)
                VALUES (?, ?, ?, ?, ?, ?, 'pending')
                """,
                (approval_id, caller_id, tool, argument_hash, _iso(now), _iso(expires_at)),
            )
            self.store.connection.commit()
        return Approval(
            id=approval_id,
            caller_id=caller_id,
            tool=tool,
            argument_hash=argument_hash,
            created_at=now,
            expires_at=expires_at,
            decision="pending",
        )

    def _rows(self, where: str, params: Sequence[Any], order: str) -> list[Approval]:
        sql = (
            "SELECT id, caller_id, tool, argument_hash, created_at, expires_at, "  # noqa: S608  # where/order are literals at every call site in this module
            "decision, decided_by, decided_at, executed_at FROM mcp_approval "
            f"{where} ORDER BY {order}"
        )
        with self.store.locked():
            rows = self.store.connection.execute(sql, list(params)).fetchall()
        return [self._from_row(row) for row in rows]

    @staticmethod
    def _from_row(row: Any) -> Approval:
        return Approval(
            id=row["id"],
            caller_id=row["caller_id"],
            tool=row["tool"],
            argument_hash=row["argument_hash"],
            created_at=_parse(row["created_at"]),
            expires_at=_parse(row["expires_at"]),
            decision=row["decision"],
            decided_by=row["decided_by"],
            decided_at=_parse(row["decided_at"]) if row["decided_at"] else None,
            executed_at=_parse(row["executed_at"]) if row["executed_at"] else None,
        )

    def latest(self, caller_id: str, tool: str, argument_hash: str) -> Optional[Approval]:
        rows = self._rows(
            "WHERE caller_id = ? AND tool = ? AND argument_hash = ?",
            (caller_id, tool, argument_hash),
            "created_at DESC, rowid DESC",
        )
        return rows[0] if rows else None

    def get(self, approval_id: str) -> Optional[Approval]:
        rows = self._rows("WHERE id = ?", (approval_id,), "rowid ASC")
        return rows[0] if rows else None

    def list_all(self) -> list[Approval]:
        return self._rows("", (), "created_at ASC, rowid ASC")

    def query(self, as_of: Optional[datetime] = None) -> list[Approval]:
        """Approvals visible at ``as_of``, with later decisions truncated away.

        ``created_at <= as_of`` alone is not a point-in-time view: a row created
        before the instant but decided or executed after it would arrive with its
        *current* decision, i.e. with knowledge from the future of that instant
        (#503). A decision stamped after ``as_of`` therefore reads as ``pending``
        with no ``decided_by``/``decided_at``, and an execution after ``as_of``
        reads as not executed.
        """

        if as_of is None:
            return self.list_all()
        return [
            _at_instant(approval, as_of)
            for approval in self._rows(
                "WHERE created_at <= ?", (_iso(as_of),), "created_at ASC, rowid ASC"
            )
        ]

    def decide(
        self, approval_id: str, decision: str, decided_by: str, now: datetime
    ) -> Approval:
        with self.store.locked():
            cursor = self.store.connection.execute(
                """
                UPDATE mcp_approval
                SET decision = ?, decided_by = ?, decided_at = ?
                WHERE id = ? AND decision = 'pending'
                """,
                (decision, decided_by, _iso(now), approval_id),
            )
            self.store.connection.commit()
            changed = cursor.rowcount
        approval = self.get(approval_id)
        if approval is None:
            raise AuthorizationError("approval_invalid", f"unknown approval: {approval_id}")
        if changed != 1:
            raise AuthorizationError(
                "approval_invalid",
                f"approval {approval_id} already decided as {approval.decision}",
            )
        return approval

    def claim(self, approval_id: str, now: datetime) -> bool:
        """Atomically mark one approved approval as executed; exactly once."""

        with self.store.locked():
            cursor = self.store.connection.execute(
                """
                UPDATE mcp_approval
                SET executed_at = ?
                WHERE id = ? AND decision = 'approved' AND executed_at IS NULL
                """,
                (_iso(now), approval_id),
            )
            self.store.connection.commit()
            return cursor.rowcount == 1


class Authorizer:
    """Enforces scope, approval, and audit rules for one caller token."""

    def __init__(
        self,
        store: Any,
        *,
        tokens: TokenRegistry,
        caller_token: Optional[str],
        write_approvals_enabled: bool = False,
        approval_ttl_seconds: int = 900,
        clock: Optional[Callable[[], datetime]] = None,
        audit_reads: bool = True,
        require_separate_approver: bool = True,
        rate_limit: Optional[RateLimit] = None,
        audit_max_rows: int = DEFAULT_AUDIT_MAX_ROWS,
    ) -> None:
        if approval_ttl_seconds <= 0:
            raise ValueError("approval_ttl_seconds must be > 0")
        self.store = store
        self.tokens = tokens
        self._caller_token = caller_token
        self.write_approvals_enabled = write_approvals_enabled
        self.audit_reads = audit_reads
        #: Separation of duties on the write path (#497): an approval the
        #: requesting caller decided itself is not an approval. Default on, so
        #: the control cannot be missing by omission; turning it off is a
        #: visibility decision recorded by ``authorizer_from_env``.
        self.require_separate_approver = require_separate_approver
        self.approval_ttl_seconds = approval_ttl_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.audit_max_rows = audit_max_rows
        self._audit = AuditLedger(store, max_rows=audit_max_rows)
        self._approvals = ApprovalLedger(store)
        # None means "no budget": the trusted local path has no caller identity
        # to limit, and service.py passes no authorizer there at all (#494 AC6).
        self.rate_limit = rate_limit
        # Caller id -> token bucket. A plain dict is safe only because this
        # authorizer is confined to one thread today: a threaded transport must
        # put a lock around the read-modify-write in ``_check_rate`` (review
        # follow-up 4 at 8fdc9492).
        self._buckets: dict[str, TokenBucket] = {}

    def now(self) -> datetime:
        stamp = self._clock()
        if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
            return stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)

    # -- internal -------------------------------------------------------
    def _authenticate(self, name: str) -> Caller:
        try:
            return self.tokens.authenticate(self._caller_token, self.now())
        except AuthorizationError as exc:
            self._record(
                caller_id="unknown",
                tool=name,
                decision="denied",
                code=exc.code,
                detail=exc.message,
            )
            raise

    def _record(
        self,
        *,
        caller_id: str,
        tool: str,
        decision: str,
        code: Optional[str] = None,
        argument_hash: Optional[str] = None,
        approval_id: Optional[str] = None,
        detail: str = "",
    ) -> None:
        self._audit.append(
            recorded_at=self.now(),
            caller_id=caller_id,
            tool=tool,
            decision=decision,
            code=code,
            argument_hash=argument_hash,
            approval_id=approval_id,
            detail=detail,
        )

    def _deny(
        self,
        *,
        caller: Caller,
        name: str,
        code: str,
        message: str,
        argument_hash: Optional[str] = None,
        approval_id: Optional[str] = None,
        expires_at: Optional[str] = None,
        decision: str = "denied",
        extra: Optional[Mapping[str, Any]] = None,
        retry_after_seconds: Optional[int] = None,
    ) -> None:
        self._record(
            caller_id=caller.id,
            tool=name,
            decision=decision,
            code=code,
            argument_hash=argument_hash,
            approval_id=approval_id,
            detail=message,
        )
        raise AuthorizationError(
            code,
            message,
            approval_id=approval_id,
            argument_hash=argument_hash,
            expires_at=expires_at,
            extra=extra,
            retry_after_seconds=retry_after_seconds,
        )

    def _check_rate(self, caller: Caller, name: str) -> None:
        """Spend one call from the caller's budget, or refuse with ``rate_limited``.

        Consulted before the scope checks so a throttled caller learns the real
        reason; the refusal is still audited through :meth:`_deny`, because a
        throttled call is evidence like any other denial.
        """

        if self.rate_limit is None:
            return
        now = self.now()
        bucket = self._buckets.get(caller.id)
        if bucket is None:
            bucket = TokenBucket(self.rate_limit, now=now)
            self._buckets[caller.id] = bucket
        allowed, retry_after = bucket.take(now)
        if allowed:
            return
        self._deny(
            caller=caller,
            name=name,
            code="rate_limited",
            message=(
                f"caller {caller.id} is limited to {self.rate_limit.calls} calls "
                f"per {self.rate_limit.window_seconds}s; retry in {retry_after}s"
            ),
            retry_after_seconds=retry_after,
        )

    # -- read side ------------------------------------------------------
    def _record_allowed_read(self, caller: Caller, name: str) -> None:
        """One row per allowed read (#424).

        Off through ``JANUS_MCP_AUDIT_READS=off`` suppresses this row only: a
        denial is recorded on the refusal path and can never be suppressed.
        """

        if self.audit_reads:
            self._record(caller_id=caller.id, tool=name, decision="allowed")

    def require_read(self, tool: str) -> Caller:
        return self.require_tool(tool, READ)

    def require_tool(self, tool: str, required: Optional[str] = None) -> Caller:
        caller = self._authenticate(tool)
        self._check_rate(caller, tool)
        declared = TOOL_SCOPES.get(tool)
        if declared is None:
            self._deny(
                caller=caller,
                name=tool,
                code="scope_denied",
                message=f"{tool} has no declared scope; denied",
            )
        if required is not None and declared != required:
            self._deny(
                caller=caller,
                name=tool,
                code="scope_denied",
                message=f"{tool} declares {declared}, not {required}; denied",
            )
        if declared not in caller.scopes:
            self._deny(
                caller=caller,
                name=tool,
                code="scope_denied",
                message=f"caller {caller.id} lacks the {declared} scope for {tool}",
            )
        if required == READ or declared == READ:
            self._record_allowed_read(caller, tool)
        return caller

    def require_resource(self, uri: str) -> Caller:
        caller = self._authenticate(uri)
        self._check_rate(caller, uri)
        if RESOURCE_SCOPES.get(uri) is None:
            self._deny(
                caller=caller,
                name=uri,
                code="scope_denied",
                message=f"{uri} has no declared scope; denied",
            )
        if READ not in caller.scopes:
            self._deny(
                caller=caller,
                name=uri,
                code="scope_denied",
                message=f"caller {caller.id} lacks the read scope for {uri}",
            )
        self._record_allowed_read(caller, uri)
        return caller

    # -- write side -----------------------------------------------------
    def authorize_write(
        self, tool: str, arguments: Mapping[str, Any], action: Callable[[], Any]
    ) -> Any:
        caller = self._authenticate(tool)
        self._check_rate(caller, tool)
        declared = TOOL_SCOPES.get(tool)
        if declared is None:
            self._deny(
                caller=caller,
                name=tool,
                code="scope_denied",
                message=f"{tool} has no declared scope; denied",
            )
        if declared != WRITE:
            self._deny(
                caller=caller,
                name=tool,
                code="scope_denied",
                message=f"{tool} declares {declared}, not {WRITE}; denied",
            )
        if WRITE not in caller.scopes:
            self._deny(
                caller=caller,
                name=tool,
                code="scope_denied",
                message=f"caller {caller.id} lacks the {declared} scope for {tool}",
            )
        if not self.write_approvals_enabled:
            self._deny(
                caller=caller,
                name=tool,
                code="write_disabled",
                message=(
                    "writes are disabled; set JANUS_MCP_WRITE_APPROVALS=1 and "
                    "grant an admin caller the admin scope"
                ),
            )

        argument_hash = canonical_argument_hash(tool, arguments)
        now = self.now()
        approval = self._approvals.latest(caller.id, tool, argument_hash)
        if approval is None:
            approval = self._approvals.create(
                caller_id=caller.id,
                tool=tool,
                argument_hash=argument_hash,
                now=now,
                ttl_seconds=self.approval_ttl_seconds,
            )
            self._deny(
                caller=caller,
                name=tool,
                code="approval_required",
                message=(
                    f"approval required for {tool}; approve {approval.id} "
                    "with an admin caller"
                ),
                argument_hash=argument_hash,
                approval_id=approval.id,
                expires_at=_iso(approval.expires_at),
                decision="approval_required",
            )

        if approval.decision == "denied":
            self._deny(
                caller=caller,
                name=tool,
                code="approval_denied",
                message=f"approval {approval.id} was denied",
                argument_hash=argument_hash,
                approval_id=approval.id,
                decision="denied",
            )
        if approval.decision == "pending":
            self._deny(
                caller=caller,
                name=tool,
                code="approval_required",
                message=f"approval {approval.id} is still pending",
                argument_hash=argument_hash,
                approval_id=approval.id,
                expires_at=_iso(approval.expires_at),
                decision="approval_required",
            )
        if approval.expires_at <= now:
            replacement = self._approvals.create(
                caller_id=caller.id,
                tool=tool,
                argument_hash=argument_hash,
                now=now,
                ttl_seconds=self.approval_ttl_seconds,
            )
            self._deny(
                caller=caller,
                name=tool,
                code="approval_expired",
                message=(
                    f"approval {approval.id} expired at {_iso(approval.expires_at)}; "
                    f"approve replacement {replacement.id}"
                ),
                argument_hash=argument_hash,
                approval_id=approval.id,
                expires_at=_iso(approval.expires_at),
                decision="approval_expired",
            )
        if approval.executed_at is not None:
            self._deny(
                caller=caller,
                name=tool,
                code="approval_consumed",
                message=f"approval {approval.id} was already executed",
                argument_hash=argument_hash,
                approval_id=approval.id,
                decision="denied",
            )
        if (
            self.require_separate_approver
            and approval.decision == "approved"
            and approval.decided_by == caller.id
        ):
            # Separation of duties (#497). Refused *before* ``claim()``: an
            # approval this caller decided itself is not a second opinion, and
            # consuming it would burn the only artefact another admin could act
            # on. A replacement is created so the next admin has a pending row
            # to decide, exactly as the expiry path does; the refused call
            # writes no store mutation beyond that.
            replacement = self._approvals.create(
                caller_id=caller.id,
                tool=tool,
                argument_hash=argument_hash,
                now=now,
                ttl_seconds=self.approval_ttl_seconds,
            )
            self._deny(
                caller=caller,
                name=tool,
                code="self_approval_refused",
                message=(
                    f"approval {approval.id} for {tool} was decided by the "
                    "requesting caller; a second admin caller must approve it"
                ),
                argument_hash=argument_hash,
                approval_id=approval.id,
                extra={
                    "tool": tool,
                    "caller_id": caller.id,
                    "next_approval_id": replacement.id,
                },
            )
        if not self._approvals.claim(approval.id, now):
            self._deny(
                caller=caller,
                name=tool,
                code="approval_consumed",
                message=f"approval {approval.id} was already executed",
                argument_hash=argument_hash,
                approval_id=approval.id,
                decision="denied",
            )

        self._record(
            caller_id=caller.id,
            tool=tool,
            decision="executed",
            argument_hash=argument_hash,
            approval_id=approval.id,
        )
        try:
            return action()
        except BaseException:
            self._record(
                caller_id=caller.id,
                tool=tool,
                decision="execution_failed",
                code="execution_failed",
                argument_hash=argument_hash,
                approval_id=approval.id,
            )
            raise

    # -- admin side -----------------------------------------------------
    def list_approvals(self, as_of: Optional[datetime] = None) -> list[dict[str, Any]]:
        self.require_tool("janus_mcp_approval_list", ADMIN)
        return [approval.to_dict() for approval in self._approvals.query(as_of)]

    def decide(self, approval_id: str, decision: str) -> dict[str, Any]:
        caller = self.require_tool("janus_mcp_approval_decide", ADMIN)
        if not self.write_approvals_enabled:
            self._deny(
                caller=caller,
                name="janus_mcp_approval_decide",
                code="write_disabled",
                message="writes are disabled; set JANUS_MCP_WRITE_APPROVALS=1 to decide approvals",
                approval_id=approval_id,
            )
        normalized = {"approve": "approved", "deny": "denied"}.get(decision, decision)
        if normalized not in {"approved", "denied"}:
            self._deny(
                caller=caller,
                name="janus_mcp_approval_decide",
                code="approval_invalid",
                message="decision must be approve or deny",
                approval_id=approval_id,
            )
        try:
            approval = self._approvals.decide(approval_id, normalized, caller.id, self.now())
        except AuthorizationError as exc:
            self._record(
                caller_id=caller.id,
                tool="janus_mcp_approval_decide",
                decision="denied",
                code=exc.code,
                approval_id=approval_id,
                detail=exc.message,
            )
            raise
        self._record(
            caller_id=caller.id,
            tool="janus_mcp_approval_decide",
            decision=normalized,
            approval_id=approval.id,
            detail=f"decided by {caller.id}",
        )
        return approval.to_dict()

    def audit(
        self,
        as_of: Optional[datetime] = None,
        limit: Optional[int] = None,
        decision: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        return self._audit.query(as_of=as_of, limit=limit, decision=decision)

    def audit_stats(self) -> dict[str, int]:
        """Retention counters for ``janus mcp audit stats``."""

        return self._audit.stats()


_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _env_flag(source: Mapping[str, str], name: str, *, default: bool) -> bool:
    """Read one boolean ``JANUS_MCP_*`` switch, or refuse an ambiguous value.

    Unlike ``JANUS_MCP_AUDIT_READS`` (where anything that is not ``off`` reads
    as on), a security switch has no useful guess: an operator who typed
    ``yes please`` gets a ``ValueError`` naming the variable, not a silent
    default in either direction.
    """

    raw = source.get(name)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    raise ValueError(f"{name} must be a boolean (one of {sorted(_TRUTHY | _FALSY)}), got {raw!r}")


def authorizer_for_token(
    store: Any,
    caller_token: Optional[str],
    tokens: TokenRegistry,
    env: Optional[Mapping[str, str]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> Authorizer:
    """Build an authorizer for one caller token and an explicit registry.

    The HTTP surface sees one bearer token per request while the process holds
    one registry, so it cannot use :func:`authorizer_from_env` (which reads the
    caller token from the environment once). Every other switch still comes
    from the same ``JANUS_MCP_*`` source, so a request-scoped authorizer is not
    a weaker configuration than the process-scoped one.
    """

    source = os.environ if env is None else env
    enabled = source.get("JANUS_MCP_WRITE_APPROVALS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    audit_reads = source.get("JANUS_MCP_AUDIT_READS", "on").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    separate_approver = _env_flag(
        source, "JANUS_MCP_REQUIRE_SEPARATE_APPROVER", default=True
    )
    if not separate_approver:
        # A security downgrade that only exists in the operator's memory is not
        # a control (#497): the process log names it once, at build time.
        logging.getLogger(__name__).info(
            "mcp: separate approver disabled; a write+admin caller may self-approve"
        )
    raw_ttl = source.get("JANUS_MCP_APPROVAL_TTL_SECONDS", "900").strip() or "900"
    try:
        ttl = int(raw_ttl)
    except ValueError as exc:
        raise ValueError("JANUS_MCP_APPROVAL_TTL_SECONDS must be an integer") from exc
    return Authorizer(
        store,
        tokens=tokens,
        caller_token=caller_token,
        write_approvals_enabled=enabled,
        approval_ttl_seconds=ttl,
        clock=clock,
        audit_reads=audit_reads,
        require_separate_approver=separate_approver,
        rate_limit=load_rate_limit(source),
        audit_max_rows=load_audit_max_rows(source),
    )


def authorizer_from_env(
    store: Any,
    env: Optional[Mapping[str, str]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> Authorizer:
    """Build an authorizer from ``JANUS_MCP_*`` environment variables.

    Fail closed: a missing registry means no caller can authenticate, and
    writes stay disabled unless ``JANUS_MCP_WRITE_APPROVALS`` is truthy.
    """

    source = os.environ if env is None else env
    return authorizer_for_token(
        store,
        source.get("JANUS_MCP_TOKEN"),
        TokenRegistry.from_env(source),
        source,
        clock,
    )
