"""Bounds for MCP tool inputs and outputs (#422).

A malformed or greedy call must not be able to exhaust the process that holds
the research record. The bound lives in the service layer, not in the FastMCP
wrapper, because a caller (or a test, or a future transport) can reach
:class:`janus.mcp.service.JanusService` directly.

Three rules, each a deliberate choice:

* an omitted limit gets :data:`DEFAULT_LIMIT` — a page, not everything;
* an out-of-range limit is **refused** with a typed code naming the maximum,
  never silently clamped, because a caller that asked for 10,000 rows has to
  learn that it was refused to be able to retry correctly;
* a file tool checks the size with ``stat`` before the file is opened, so an
  oversized input costs one syscall and never reaches the parser.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

#: Rows a list-shaped tool returns when the caller does not say how many it wants.
DEFAULT_LIMIT = 200
#: Rows a caller may ask for in one call.
MAX_LIMIT = 1000
#: Bytes a single file input may have before it is refused unread.
MAX_TOOL_FILE_BYTES = 8 * 1024 * 1024

#: Ceilings an operator may raise a bound to; above these a value is a typo.
HARD_MAX_LIMIT = 10_000
HARD_MAX_TOOL_FILE_BYTES = 64 * 1024 * 1024

ENV_DEFAULT_LIMIT = "JANUS_MCP_DEFAULT_LIMIT"
ENV_MAX_LIMIT = "JANUS_MCP_MAX_LIMIT"
ENV_MAX_TOOL_FILE_BYTES = "JANUS_MCP_MAX_TOOL_FILE_BYTES"


class LimitsConfigError(ValueError):
    """A ``JANUS_MCP_*`` bound is not a usable number; the variable is named."""


class PathOutsideRoot(ValueError):
    """A caller named a path outside the root that capability was configured with.

    The refusal happens *before* the file is stat'ed or opened, so a read-scope
    caller cannot use the file tools as a host-filesystem existence oracle. The
    message names the capability, never the path (#502 AC4).
    """

    code = "path_outside_root"

    def __init__(self, capability: str, detail: str = "") -> None:
        message = f"{capability} path is outside the configured root"
        super().__init__(f"{message}: {detail}" if detail else message)
        self.capability = capability


class InputBoundsError(Exception):
    """A caller asked for more than the host allows.

    Carries a stable ``code`` (``limit_out_of_range``, ``offset_out_of_range``,
    ``payload_too_large``) and the ceiling it hit, so the error surfaced through
    the MCP wrapper tells the caller what a valid retry looks like.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        limit: Optional[int] = None,
        max: Optional[int] = None,
        purpose: Optional[str] = None,
        limit_bytes: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.limit = limit
        self.max = max
        self.purpose = purpose
        self.limit_bytes = limit_bytes

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        for key in ("limit", "max", "purpose", "limit_bytes"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


@dataclass(frozen=True)
class Limits:
    """One resolved set of bounds."""

    default_limit: int = DEFAULT_LIMIT
    max_limit: int = MAX_LIMIT
    max_tool_file_bytes: int = MAX_TOOL_FILE_BYTES


def _int_env(
    source: Mapping[str, str],
    name: str,
    default: int,
    *,
    ceiling: int,
) -> int:
    raw = source.get(name)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise LimitsConfigError(f"{name} must be an integer, got {text!r}") from exc
    if value < 1:
        raise LimitsConfigError(f"{name} must be at least 1, got {value}")
    if value > ceiling:
        raise LimitsConfigError(f"{name}={value} exceeds the hard ceiling {ceiling}")
    return value


def load_limits(env: Optional[Mapping[str, str]] = None) -> Limits:
    """Resolve the bounds from ``JANUS_MCP_*`` variables, validating each.

    Read on every call, not cached at import: an operator who sets the variable
    and restarts the tool gets the new bound, and a test can monkeypatch the
    environment without reloading the module.
    """

    source = os.environ if env is None else env
    max_limit = _int_env(source, ENV_MAX_LIMIT, MAX_LIMIT, ceiling=HARD_MAX_LIMIT)
    default_limit = _int_env(
        source,
        ENV_DEFAULT_LIMIT,
        min(DEFAULT_LIMIT, max_limit),
        ceiling=max_limit,
    )
    max_tool_file_bytes = _int_env(
        source,
        ENV_MAX_TOOL_FILE_BYTES,
        MAX_TOOL_FILE_BYTES,
        ceiling=HARD_MAX_TOOL_FILE_BYTES,
    )
    return Limits(
        default_limit=default_limit,
        max_limit=max_limit,
        max_tool_file_bytes=max_tool_file_bytes,
    )


def check_limit(limit: Optional[int], *, limits: Optional[Limits] = None) -> int:
    """Return the effective row bound, or refuse an out-of-range request."""

    active = limits or load_limits()
    if limit is None:
        return active.default_limit
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise InputBoundsError(
            "limit_out_of_range",
            f"limit must be an integer between 1 and {active.max_limit}, got {limit!r}",
            max=active.max_limit,
        )
    if limit < 1 or limit > active.max_limit:
        raise InputBoundsError(
            "limit_out_of_range",
            f"limit {limit} is out of range; maximum is {active.max_limit}",
            limit=limit,
            max=active.max_limit,
        )
    return limit


def check_offset(offset: int) -> int:
    """Validate a page offset; a negative offset is a bad request, not an empty page."""

    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise InputBoundsError(
            "offset_out_of_range",
            f"offset must be a non-negative integer, got {offset!r}",
            limit=offset if isinstance(offset, int) and not isinstance(offset, bool) else None,
        )
    return offset


def check_file_size(
    path: Path, *, purpose: str, limits: Optional[Limits] = None
) -> None:
    """Refuse an oversized file before anything opens it.

    ``stat`` is the only syscall here: the file is never read, so a sparse or
    hostile file costs one inode lookup. A missing file raises the ordinary
    ``FileNotFoundError`` — the caller boundary turns that into ``path_missing``
    through :mod:`janus.mcp.errors`.
    """

    active = limits or load_limits()
    size = Path(path).stat().st_size
    if size > active.max_tool_file_bytes:
        raise InputBoundsError(
            "payload_too_large",
            f"{purpose} is {size} bytes; the ceiling is {active.max_tool_file_bytes}",
            purpose=purpose,
            limit_bytes=active.max_tool_file_bytes,
        )
