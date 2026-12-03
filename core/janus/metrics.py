"""Local, opt-in metrics for one Janus run (#57, JAN-092).

Metrics are counters held in this process and rendered on demand. Nothing is
pushed anywhere: there is no endpoint, no background thread and no timer. The
switch is ``JANUS_METRICS``; with it unset every helper returns immediately.

Three names are fixed because they are what an operator reads first: latency,
errors and data freshness. Any other name is still accepted, so a caller can add
a counter without changing this module.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

METRICS_ENV = "JANUS_METRICS"

LATENCY_MS = "janus_latency_ms_total"
ERRORS = "janus_errors_total"
DATA_FRESHNESS_SECONDS = "janus_data_freshness_seconds"

KNOWN_NAMES: tuple[str, ...] = (LATENCY_MS, ERRORS, DATA_FRESHNESS_SECONDS)

_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_TRUE = {"1", "true", "yes", "on"}


def metrics_enabled() -> bool:
    """Whether ``JANUS_METRICS`` turns collection on right now."""

    return str(os.environ.get(METRICS_ENV, "")).strip().lower() in _TRUE


def _key(name: str, labels: Mapping[str, Any]) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted((str(key), str(value)) for key, value in labels.items()))


def increment(name: str, value: float = 1.0, **labels: Any) -> None:
    """Add ``value`` to the counter ``name`` with these labels; no-op when off."""

    if not metrics_enabled():
        return
    key = _key(name, labels)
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


def _render(key: tuple[str, tuple[tuple[str, str], ...]]) -> str:
    name, labels = key
    if not labels:
        return name
    rendered = ",".join(f"{label}={value}" for label, value in labels)
    return f"{name}{{{rendered}}}"


def snapshot() -> dict[str, float]:
    """Every counter collected so far, keyed by name and its labels."""

    return {_render(key): value for key, value in sorted(_COUNTERS.items())}


def reset() -> None:
    """Drop every counter; used by tests and by a caller starting a new run."""

    _COUNTERS.clear()
