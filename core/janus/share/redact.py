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
KEY_SUFFIXES = ("apikey", "secret", "token", "password", "privatekey")

# One boundary class for `_`, `-`, `.` and whitespace: `client_secret`,
# `clientSecret`, `Client-Secret` and `client.secret` are the same name. Without
# this a payload from a JS/Go producer (camelCase) or a hyphenated HTTP header
# name (`X-Api-Key`) walks past a snake_case-only set.
_BOUNDARY = re.compile(r"[-_.\s]+")


def _normalized_name(key: str) -> str:
    """The key with casing and `_`/`-`/`.`/space boundaries removed."""

    return _BOUNDARY.sub("", key.strip().lower())


KEY_NAMES_NORMALIZED = frozenset(_normalized_name(name) for name in KEY_NAMES)

SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("shape:github", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("shape:github", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    # `(?<![A-Za-z0-9_])sk-(?:[A-Za-z0-9]+-)*[A-Za-z0-9_]{20,}`, not
    # `sk-[A-Za-z0-9_-]{20,}`: `sk-proj-…` and `sk-ant-api03-…` carry hyphens, but
    # allowing a hyphen in the random tail makes `risk-adjusted-returns-of-the-model`
    # a match. Only a 20+ character final segment counts. The lookbehind keeps `sk-`
    # from matching inside a word (`risk-`, `task-`, `disk-`); it is not `\b`,
    # because `_` is a word character but must still open a token (`_sk-…`,
    # `prefix_sk-…` are keys pasted after an underscore, and are refused).
    (
        "shape:openai",
        re.compile(r"(?<![A-Za-z0-9])sk-(?:[A-Za-z0-9]+-)*[A-Za-z0-9_]{20,}"),
    ),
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
    normalized = _normalized_name(key)
    return normalized in KEY_NAMES_NORMALIZED or normalized.endswith(KEY_SUFFIXES)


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
