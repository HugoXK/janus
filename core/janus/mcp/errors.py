"""Sanitized error payloads for the MCP boundary (#423).

The MCP surface returns its failures to a *caller*, not to the operator. The
operating system's own wording carries absolute paths — the user's home and
folder layout — so every non-authorization failure is reshaped here before it
leaves the process:

* a stable ``code`` per exception class, so a caller branches on a value
  instead of parsing prose;
* the message with every absolute path replaced by ``<path>``;
* a ``correlation_id`` that ties the payload to one ``DEBUG`` log line holding
  the **full** text, because diagnostics are moved, not deleted.

Success payloads never pass through this module, and
:meth:`janus.mcp.auth.AuthorizationError.to_dict` is returned verbatim: it
already carries no path.
"""

from __future__ import annotations

import logging
import re
import secrets
from pathlib import Path
from typing import Any, Optional, Sequence

from ..eval.bundle import InvalidBundleInput
from .limits import InputBoundsError

logger = logging.getLogger("janus.mcp.errors")

#: Ordered: the first matching class wins, so a subclass must come first.
_CODE_BY_TYPE: tuple[tuple[type[BaseException], str], ...] = (
    (InvalidBundleInput, "bundle_input_invalid"),
    (FileNotFoundError, "path_missing"),
    (IsADirectoryError, "path_invalid"),
    (PermissionError, "path_denied"),
    (KeyError, "key_missing"),
)

#: A ``file://`` URL. It is rewritten first, because its path follows ``:``
#: and the Unix lookbehind below deliberately keeps every scheme alone (#594).
_FILE_URL = re.compile(r"file://[^\s'\"<>|,;`]*")
#: A Unix absolute path token. The lookbehind keeps ``janus://theses`` and
#: ``https://example.com/x`` out: both are preceded by ``:`` or ``/``.
_UNIX_ABSOLUTE = re.compile(r"(?<![\w:/.<])/(?:[^\s'\"<>|,;`]+)")
#: ``C:\Users\...`` and ``C:/Users/...``; the lookbehind keeps ``s://`` in a URL out.
_WINDOWS_ABSOLUTE = re.compile(r"(?<![\w])[A-Za-z]:[\\/][^\s'\"<>|,;`]*")

CODE_INTERNAL = "internal_error"


def new_correlation_id() -> str:
    """A short id that is unique per failure and safe to show to a caller."""

    return secrets.token_hex(8)


def sanitize_message(message: str, *, roots: Sequence[Path] = ()) -> str:
    """Replace every absolute path in ``message`` with ``<path>``.

    ``roots`` are stripped first (they are the configured home, store directory
    and scenarios root), then any remaining absolute token — a path outside the
    roots is exactly the interesting case, because it is caller-supplied.
    """

    text = str(message)
    seen: set[str] = set()
    for root in roots:
        for candidate in (str(root), str(Path(root))):
            if candidate and candidate not in seen:
                seen.add(candidate)
                text = text.replace(candidate, "<path>")
    text = _FILE_URL.sub("file://<path>", text)
    text = _UNIX_ABSOLUTE.sub("<path>", text)
    return _WINDOWS_ABSOLUTE.sub("<path>", text)


def _code_for(exc: BaseException) -> str:
    # A typed refusal carries its own stable code (``InputBoundsError``,
    # ``PathOutsideRoot``, ``TemporalVisibilityError``); anything else is
    # classified by its class below.
    declared = getattr(exc, "code", None)
    if isinstance(declared, str) and declared:
        return declared
    for exception_type, code in _CODE_BY_TYPE:
        if isinstance(exc, exception_type):
            return code
    return CODE_INTERNAL


def public_error(
    exc: BaseException,
    *,
    roots: Sequence[Path] = (),
    correlation_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return ``{"error": {"code", "message", "correlation_id", ...}}``.

    The full message with the real path goes to ``janus.mcp.errors`` at
    ``DEBUG`` under the same correlation id, so an operator can answer "what
    did the caller actually see" without the caller learning the layout.
    """

    cid = correlation_id or new_correlation_id()
    message = str(exc) or type(exc).__name__
    detail: dict[str, Any] = {
        "code": _code_for(exc),
        "message": sanitize_message(message, roots=roots),
        "correlation_id": cid,
    }
    if isinstance(exc, InputBoundsError):
        for key in ("limit", "max", "purpose", "limit_bytes"):
            value = getattr(exc, key)
            if value is not None:
                detail[key] = value
    logger.debug(
        "mcp error correlation_id=%s type=%s: %s", cid, type(exc).__name__, message
    )
    return {"error": detail}
