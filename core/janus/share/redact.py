"""Refuse credential-shaped fields before a share payload is stored or signed.

The outbound boundary filtered *licensing* and nothing else: `guard_outbound()`
decides on the sources a payload names, so a `{"api_key": "..."}` field rode
through `ShareService.request()` into `share_request.payload`, into the `requested`
audit row's hash, and — after approval — into a signed envelope. A signature
makes that worse rather than better: it is positive evidence the key left on
purpose.

Four rules, fixed and closed. No entropy score and no "looks random" heuristic:
this refusal runs on legitimate briefs, and a rule that cannot be predicted from
the documentation would turn a false positive into a blocked release.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional, Sequence

from ..config import Settings

KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "private_key",
        "secret_key",
        "access_key",
        "aws_secret_access_key",
        "bearer",
        "x-amz-security-token",
        "authorization",
        "cookie",
        "set-cookie",
        "set_cookie",
        "x-api-key",
        "x_api_key",
    }
)
KEY_SUFFIX = "_api_key"

SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("shape:github", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("shape:github", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("shape:openai", re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("shape:aws", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("shape:slack", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("shape:private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


class SharePayloadRefused(ValueError):
    """A payload carried a credential; ``paths`` names where, never what."""

    def __init__(self, rule: str, paths: Sequence[str]) -> None:
        self.rule = rule
        self.paths: tuple[str, ...] = tuple(paths)
        super().__init__(
            f"share payload refused: {rule} at {len(self.paths)} path(s): "
            f"{', '.join(self.paths)}"
        )


def _name_is_credential(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in KEY_NAMES or lowered.endswith(KEY_SUFFIX)


def _configured_values(settings: Optional[Settings]) -> tuple[str, ...]:
    if settings is None:
        return ()
    return tuple(value for value in settings.providers.values() if value)


def _walk(node: Any, path: str, findings: list[tuple[str, str]], values: Iterable[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if _name_is_credential(str(key)):
                findings.append(("key-name", child))
            _walk(value, child, findings, values)
        return
    if isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            _walk(value, f"{path}[{index}]", findings, values)
        return
    if not isinstance(node, str):
        return
    for secret in values:
        if secret in node:
            findings.append(("configured-value", path))
            return  # one rule per path, so a path is never listed twice
    for rule, pattern in SHAPES:
        if pattern.search(node):
            findings.append((rule, path))
            break


def scan_credentials(
    payload: Any, settings: Optional[Settings] = None
) -> list[tuple[str, str]]:
    """Every ``(rule, path)`` finding, deterministic and sorted by path.

    One rule per path, by design: a value that is both a `sk-…` shape and a
    configured provider value reports the first rule that matched. The list is a
    refusal driver, not an exhaustive diagnosis of a single path.
    """

    findings: list[tuple[str, str]] = []
    _walk(payload, "", findings, _configured_values(settings))
    # One path, one rule. A key-name hit and a shape hit can both land on the
    # same scalar; keep the first (the key name, appended before descending) so
    # the message never lists a path twice.
    unique: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for finding in findings:
        if finding[1] in seen_paths:
            continue
        seen_paths.add(finding[1])
        unique.append(finding)
    return sorted(unique, key=lambda finding: (finding[1], finding[0]))


def find_credentials(payload: Any, settings: Optional[Settings] = None) -> tuple[str, ...]:
    """The sorted paths that carry a credential; empty means the payload is clean."""

    return tuple(path for _, path in scan_credentials(payload, settings))


def refuse_credentials(payload: Any, settings: Optional[Settings] = None) -> None:
    """Raise :class:`SharePayloadRefused` for the first offending rule."""

    findings = scan_credentials(payload, settings)
    if findings:
        raise SharePayloadRefused(findings[0][0], [path for _, path in findings])
