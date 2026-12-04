from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping, Optional

LOGGER_NAME = "janus"
_CORRELATION: ContextVar[dict[str, Any] | None] = ContextVar(
    "janus_correlation", default=None
)
_SENSITIVE_MARKERS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
)
REDACTED = "***"

_PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_URL_USERINFO = re.compile(r"(?i)\b(https?://)([^/\s:@]+):([^/\s@]+)@")
_BEARER_TOKEN = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])("
    r"api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret|token|password|passwd"
    r")(\s*[=:]\s*)(?!\\?[\"'])([^\s&,;\"'<>]+)"
)
_QUOTED_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?P<key>api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret|token|password|passwd)"
    r"(?P<key_close>(?:\\?[\"'])?)"
    r"(?P<sep>\s*[=:]\s*)"
    r"(?P<esc>\\?)(?P<quote>[\"'])"
    # The value may contain escaped characters, including an escaped quote.
    # `.*?` stopped at the first escaped quote, closed the span there, and left
    # the tail of the value visible (`api_key="***\"cd"`), which is worse than
    # leaving it unmasked because the line reads as masked.
    r"(?P<value>(?:\\.|(?!(?P=quote)).)*?)"
    r"(?P=quote)"
)
_SECRET_SHAPE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}"
    r"|sk_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16})\b"
)


def _is_sensitive(key: Any) -> bool:
    text = str(key).lower().replace("-", "_")
    return any(marker in text for marker in _SENSITIVE_MARKERS)


def _masked(_match: re.Match[str]) -> str:
    return REDACTED


def _mask_url_userinfo(match: re.Match[str]) -> str:
    return f"{match.group(1)}{REDACTED}@"


def _mask_bearer(match: re.Match[str]) -> str:
    return f"{match.group(1)}{REDACTED}"


def _mask_quoted_assignment(match: re.Match[str]) -> str:
    return (
        f"{match.group('key')}{match.group('key_close')}{match.group('sep')}"
        f"{match.group('esc')}{match.group('quote')}{REDACTED}"
        f"{match.group('quote')}"
    )


def _mask_assignment(match: re.Match[str]) -> str:
    return f"{match.group(1)}{match.group(2)}{REDACTED}"


@dataclass(frozen=True)
class RedactionRule:
    """One named masking rule. The single source every scrubber consumes."""

    name: str
    pattern: re.Pattern[str]
    replacement: Callable[[re.Match[str]], str]


REDACTION_RULES: tuple[RedactionRule, ...] = (
    RedactionRule("pem_private_key", _PEM_PRIVATE_KEY, _masked),
    RedactionRule("url_userinfo", _URL_USERINFO, _mask_url_userinfo),
    RedactionRule("bearer_token", _BEARER_TOKEN, _mask_bearer),
    RedactionRule(
        "quoted_secret_assignment", _QUOTED_SECRET_ASSIGNMENT, _mask_quoted_assignment
    ),
    RedactionRule("secret_assignment", _SECRET_ASSIGNMENT, _mask_assignment),
    RedactionRule("secret_shape", _SECRET_SHAPE, _masked),
)


def redaction_rule_names() -> tuple[str, ...]:
    """Every masking rule name, in the order the rules are applied."""

    return tuple(rule.name for rule in REDACTION_RULES)


def scrub_with_rules(text: str) -> tuple[str, tuple[str, ...]]:
    """Mask ``text`` and report which named rules matched."""

    matched: list[str] = []
    for rule in REDACTION_RULES:
        rewritten, hits = rule.pattern.subn(rule.replacement, text)
        if hits:
            matched.append(rule.name)
        text = rewritten
    return text, tuple(matched)


def _scrub_text(text: str) -> str:
    """Mask credential patterns inside free-form text."""

    return scrub_with_rules(text)[0]


def redact(value: Any, *, key: Optional[str] = None) -> Any:
    """Return a copy with likely secrets masked at any depth.

    Free-form strings are scrubbed for credential patterns as well, so a
    provider error carrying ``?api_key=...`` or ``Authorization: Bearer ...``
    is masked even when it is stored under a non-sensitive key.
    """

    if key is not None and _is_sensitive(key):
        return REDACTED
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, Mapping):
        return {
            str(item_key): redact(item_value, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def current_correlation() -> dict[str, Any]:
    return dict(_CORRELATION.get() or {})


@contextmanager
def correlation_scope(**fields: Any) -> Iterator[dict[str, Any]]:
    """Merge correlation fields for the duration of a block."""

    merged = {**current_correlation(), **{key: value for key, value in fields.items() if value is not None}}
    token = _CORRELATION.set(merged)
    try:
        yield merged
    finally:
        _CORRELATION.reset(token)


@contextmanager
def inherit_correlation(**defaults: Any) -> Iterator[dict[str, Any]]:
    """Fill correlation fields the ambient scope does not already carry.

    An entry point that can be called outside any scope (a standalone
    ``forecast`` or ``review``) needs ``run_id``/``entity_id``/``as_of`` on its
    span.  ``correlation_scope`` lets an explicit value win, which would clobber
    a caller's scope — the demo records its forecast under the demo's own
    ``run_id`` and that must not change.  So only absent fields are filled here.
    """

    ambient = current_correlation()
    missing = {
        key: value
        for key, value in defaults.items()
        if value is not None and ambient.get(key) is None
    }
    with correlation_scope(**missing) as scope:
        yield scope


def correlation_stamp(value: datetime) -> str:
    """Spell one instant one way: an aware value in UTC.

    The scope feeds a span that carries no ``as_of`` attribute of its own, and
    the span file and the metric keys already write aware instants in UTC, so a
    ``+08:00`` cut must not reach the scope in its original spelling. A naive
    value has no fixed instant, so it is refused like every other boundary in
    the tree (``UtcModel``, ``--as-of``) instead of being printed as a second
    spelling of an instant nobody can name.
    """

    if value.tzinfo is None:
        raise ValueError(
            "as_of must be a timezone-aware datetime; a naive value has no fixed instant"
        )
    return value.astimezone(timezone.utc).isoformat()


class JsonFormatter(logging.Formatter):
    """One JSON object per line with stable keys and redacted fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        structured = getattr(record, "janus", None)
        if isinstance(structured, Mapping):
            for structured_key, structured_value in structured.items():
                payload.setdefault(str(structured_key), structured_value)
        else:
            payload["event"] = record.getMessage()
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(redact(payload), sort_keys=True, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        structured = getattr(record, "janus", None)
        if not isinstance(structured, Mapping):
            return _scrub_text(base)
        extra = " ".join(
            f"{key}={value}"
            for key, value in redact(structured).items()
            if key != "event"
        )
        event = redact(structured.get("event", record.getMessage()))
        return _scrub_text(f"{base} {event}" + (f" {extra}" if extra else ""))


def configure_logging(
    level: str = "INFO", log_format: str = "text"
) -> logging.Logger:
    """Configure the ``janus`` logger once with JSON or text output."""

    normalized = str(level).upper()
    if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError(f"invalid log level: {level}")
    normalized_format = str(log_format).lower()
    if normalized_format not in {"text", "json"}:
        raise ValueError(f"invalid log format: {log_format}")

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(normalized)
    logger.propagate = True
    for existing in list(logger.handlers):
        if getattr(existing, "_janus_console", False):
            logger.removeHandler(existing)
    handler = logging.StreamHandler()
    handler._janus_console = True  # type: ignore[attr-defined]
    handler.setLevel(normalized)
    if normalized_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(TextFormatter("%(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    return logger


def log_event(
    event: str,
    *,
    level: int = logging.INFO,
    logger: Optional[logging.Logger] = None,
    **fields: Any,
) -> None:
    payload = {
        "event": event,
        **current_correlation(),
        **fields,
    }
    target = logger or logging.getLogger(LOGGER_NAME)
    target.log(level, event, extra={"janus": redact(payload)})
