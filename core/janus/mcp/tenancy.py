"""Per-caller store isolation for the MCP surface (#574, #575).

The stdio transport is a trust boundary, but until now every caller opened the
same database: ``build_server`` resolved ``settings.database`` once and handed
it to every session. This module owns the two halves of closing that gap.

* The pure rule (#574): a caller id maps to ``<home>/callers/<id>/janus.db``,
  next to a ``caller.json`` that records the id as the operator wrote it. An id
  that would leave the callers directory, or that collides with an existing
  caller after slugging, is refused with a typed :class:`TenancyError` — never
  rewritten into a different directory.
* The wiring (#575): :func:`resolve_caller` turns the configured token into a
  ``Caller`` through the existing :class:`~janus.mcp.auth.TokenRegistry`, and
  :func:`record_server_start` appends the one audit row that says which store a
  server opened — by digest, so the location is auditable without the absolute
  path reaching the ledger.

Nothing here opens or migrates a store: :func:`caller_store_path` only creates
the caller directory, and a test asserts that no database file appears. The
caller's id is matched exactly against the recorded one, so ``Foo`` and ``foo``
are a collision rather than a silent share of the same database.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union

from .auth import AuditLedger, Caller, TokenRegistry, load_audit_max_rows

#: Set to ``1``/``true``/``yes``/``on`` to open one store per caller. Unset, or
#: ``shared``/``0``/``false``, keeps every caller on ``settings.database``.
ENV_ISOLATION = "JANUS_MCP_ISOLATION"
#: The token the caller presents; it is resolved once, at server construction.
ENV_CALLER_TOKEN = "JANUS_MCP_TOKEN"  # noqa: S105  # the variable name, not a secret

CALLER_ID_RULE = "^[a-z0-9][a-z0-9-]{0,63}$"
_CALLER_ID = re.compile(CALLER_ID_RULE)

CALLERS_DIRNAME = "callers"
METADATA_NAME = "caller.json"
STORE_NAME = "janus.db"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"", "0", "false", "no", "off", "shared"})


class TenancyError(Exception):
    """A caller id, or the isolation switch, that cannot be honoured.

    Carries a stable ``code`` so a refusal is testable and an operator can act
    on it, and names the offending id: a caller that mistypes its id must be
    told which id was refused, not handed somebody else's store.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def isolation_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Read the isolation switch, refusing a value that is neither on nor off.

    A typo must not silently pick a side: an unrecognised value raises rather
    than defaulting to shared storage, because the shared store is the weaker
    of the two outcomes.
    """

    source = os.environ if env is None else env
    raw = str(source.get(ENV_ISOLATION, "") or "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    raise TenancyError(
        "isolation_value_invalid",
        f"{ENV_ISOLATION}={raw!r} is not a boolean; use one of "
        f"{sorted(_TRUTHY)} or {sorted(_FALSY - {''})}",
    )


def _validate_caller_id(caller_id: Any) -> str:
    """Return the slug for ``caller_id`` or raise ``caller_id_invalid``.

    The rule is applied to the lowercased id, and the slug used on disk is that
    lowercased id: the rule admits nothing but ``[a-z0-9-]``, so slugging cannot
    invent a different name. Casing is kept in ``caller.json`` instead, where it
    is compared exactly (see :func:`caller_store_path`).
    """

    if not isinstance(caller_id, str) or not caller_id:
        raise TenancyError(
            "caller_id_invalid",
            f"caller id {caller_id!r} must match {CALLER_ID_RULE}",
        )
    slug = caller_id.lower()
    if not _CALLER_ID.fullmatch(slug):
        raise TenancyError(
            "caller_id_invalid",
            f"caller id {caller_id!r} must match {CALLER_ID_RULE}",
        )
    return slug


def _read_recorded_id(metadata: Path, caller_id: str) -> str:
    try:
        payload = json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TenancyError(
            "caller_metadata_invalid",
            f"caller {caller_id!r}: cannot read {metadata.name}: {exc}",
        ) from None
    recorded = payload.get("caller_id") if isinstance(payload, Mapping) else None
    if not isinstance(recorded, str) or not recorded:
        raise TenancyError(
            "caller_metadata_invalid",
            f"caller {caller_id!r}: {metadata.name} has no caller_id",
        )
    return recorded


def caller_store_path(home: Union[str, Path], caller_id: str) -> Path:
    """Resolve one caller to its store path, creating the caller directory.

    Idempotent for the same id: a second call with the same spelling returns the
    same path. A different spelling that slugs to the same directory — ``Foo``
    after ``foo`` — is refused as ``caller_id_collision`` naming both ids,
    because two ids must never share one store. No database file is created
    here; opening the store is the wiring's job.
    """

    directory = Path(home) / CALLERS_DIRNAME / _validate_caller_id(caller_id)
    metadata = directory / METADATA_NAME
    if metadata.exists():
        recorded = _read_recorded_id(metadata, caller_id)
        if recorded != caller_id:
            raise TenancyError(
                "caller_id_collision",
                f"caller id {caller_id!r} collides with existing caller "
                f"{recorded!r}: both map to {directory.name!r}",
            )
        return directory / STORE_NAME
    if directory.exists():
        raise TenancyError(
            "caller_metadata_invalid",
            f"caller {caller_id!r}: {directory.name!r} exists without {METADATA_NAME}",
        )
    directory.mkdir(parents=True, exist_ok=True)
    metadata.write_text(
        json.dumps({"caller_id": caller_id}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return directory / STORE_NAME


def resolve_caller(
    env: Optional[Mapping[str, str]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> Caller:
    """Authenticate the configured token once, or fail closed.

    A missing, unknown or expired token raises :class:`AuthorizationError` from
    the registry; there is no fallback to an anonymous identity and therefore no
    fallback to the shared store.
    """

    source = os.environ if env is None else env
    tokens = TokenRegistry.from_env(source)
    now = clock() if clock is not None else datetime.now(timezone.utc)
    return tokens.authenticate(source.get(ENV_CALLER_TOKEN), now)


def store_digest(store_path: Union[str, Path]) -> str:
    """First 12 hex of ``sha256`` over the resolved absolute store path.

    ``realpath`` rather than ``abspath``: the same store reached through a
    symlink must produce one digest, or the ``server.start`` row stops being a
    join key (#608 review F3).
    """

    absolute = os.path.realpath(str(store_path))
    return hashlib.sha256(absolute.encode("utf-8")).hexdigest()[:12]


def record_server_start(
    store: Any,
    caller_id: str,
    store_path: Union[str, Path],
    env: Optional[Mapping[str, str]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> str:
    """Append the single ``server.start`` row for one constructed server.

    The row carries the caller id and the store digest, never the token and
    never the absolute path: an operator can tell two servers apart and match a
    session to a store without the ledger becoming a map of the filesystem.
    """

    digest = store_digest(store_path)
    ledger = AuditLedger(store, max_rows=load_audit_max_rows(os.environ if env is None else env))
    ledger.append(
        recorded_at=clock() if clock is not None else datetime.now(timezone.utc),
        caller_id=caller_id,
        tool="server.start",
        decision="store_opened",
        detail=f"sha256:{digest}",
    )
    return digest
