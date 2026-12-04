"""Local, opt-in metrics for one Janus run (#57, JAN-092).

Metrics are counters held in this process and rendered on demand. Nothing is
pushed anywhere: there is no endpoint, no background thread and no timer. The
switch is ``JANUS_METRICS``; with it unset every helper returns immediately.

A counter key carries whatever correlation the caller is inside — ``run_id``,
``entity_id`` and ``as_of`` — merged from ``logging.current_correlation()``, so a
provenance question is answerable from the metric key alone, exactly as it is
from a span record. Three names are fixed; any other name is still accepted, so a
caller can add a counter without changing this module. ``snapshot()`` is the read
path today; there is no CLI for it.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Mapping

from .logging import current_correlation, redact

METRICS_ENV = "JANUS_METRICS"

LATENCY_MS = "janus_latency_ms_total"
ERRORS = "janus_errors_total"
DATA_FRESHNESS_SECONDS = "janus_data_freshness_seconds"

KNOWN_NAMES: tuple[str, ...] = (LATENCY_MS, ERRORS, DATA_FRESHNESS_SECONDS)

# Single-threaded only, by design: one run, one process, no lock.
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_TRUE = {"1", "true", "yes", "on"}
_ESCAPED = {
    "\\": "\\\\",
    ",": "\\,",
    "=": "\\=",
    "}": "\\}",
    "{": "\\{",
    "\n": "\\n",
    "\r": "\\r",
}


def metrics_enabled() -> bool:
    """Whether ``JANUS_METRICS`` turns collection on right now."""

    return str(os.environ.get(METRICS_ENV, "")).strip().lower() in _TRUE


def _label_text(value: Any) -> str:
    """One label value as text; an aware datetime renders in UTC, as a span does."""

    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.isoformat()
    return str(value)


def _key(name: str, labels: Mapping[str, Any]) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted((str(key), _label_text(value)) for key, value in labels.items()))


def increment(name: str, value: float = 1.0, **labels: Any) -> None:
    """Add ``value`` to the counter ``name`` with these labels; no-op when off.

    Correlation fields the caller is inside join the labels, so every metric
    carries ``run_id``/``entity_id``/``as_of`` without a per-call edit. A label
    passed here wins over the same field from the correlation scope.
    """

    if not metrics_enabled():
        return
    correlated = {
        key: field for key, field in current_correlation().items() if field is not None
    }
    # Labels are masked like every other surface: a caller forwarding attributes
    # must not be able to route a credential into ``snapshot()``.
    labelled = redact({**correlated, **labels})
    key = _key(name, labelled)
    _COUNTERS[key] = _COUNTERS.get(key, 0.0) + float(value)


def observe_latency(milliseconds: float, **labels: Any) -> None:
    """Add one span's duration to ``janus_latency_ms_total``.

    The value accumulates: two spans of the same ``stage`` sum, so the number
    reads as the time that stage spent, not as its latest duration.
    """

    increment(LATENCY_MS, milliseconds, **labels)


def count_error(kind: str, **labels: Any) -> None:
    """Count one error under ``janus_errors_total`` with its kind."""

    increment(ERRORS, 1, kind=kind, **labels)


def observe_freshness(seconds: float, **labels: Any) -> None:
    """Count the age of the newest row seen, under ``janus_data_freshness_seconds``."""

    increment(DATA_FRESHNESS_SECONDS, seconds, **labels)


def _escape(text: str) -> str:
    """Escape the characters that separate a rendered key's parts.

    A newline becomes the two characters ``\\n``, never a backslash followed by a
    raw newline: one rendered key must stay one line, or a label value could forge
    a second series for anything that prints the snapshot.
    """

    return "".join(_ESCAPED.get(char, char) for char in text)


def _render(key: tuple[str, tuple[tuple[str, str], ...]]) -> str:
    name, labels = key
    if not labels:
        return _escape(name)
    rendered = ",".join(
        f"{_escape(label)}={_escape(value)}" for label, value in labels
    )
    return f"{_escape(name)}{{{rendered}}}"


def snapshot() -> dict[str, float]:
    """Every counter collected so far, keyed by name and its labels."""

    return {_render(key): value for key, value in sorted(_COUNTERS.items())}


def reset() -> None:
    """Drop every counter; used by tests and by a caller starting a new run."""

    _COUNTERS.clear()
