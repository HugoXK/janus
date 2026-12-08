"""Local, opt-in metrics for one Janus run (#57, JAN-092).

Metrics are counters held in this process and rendered on demand. Nothing is
pushed anywhere: there is no endpoint, no background thread and no timer. The
switch is ``JANUS_METRICS``; with it unset every helper returns immediately.

A counter key carries whatever correlation the caller is inside — ``run_id``,
``entity_id`` and ``as_of`` — merged from ``logging.current_correlation()``, so a
provenance question is answerable from the metric key alone, exactly as it is
from a span record. Three names are fixed; any other name is still accepted, so a
caller can add a counter without changing this module. ``snapshot()`` is the
counter read path and ``janus metrics`` prints it; ``percentile()`` and
``slo()`` are the two derived reads (``#157``) and stay in-process because they
need arguments a snapshot cannot infer.

Two key spaces are bounded, and each bound has its own overflow policy:

* counters: at most ``MAX_COUNTER_KEYS`` distinct keys; past the cap a new label
  set collapses into one ``overflow="1"`` key per metric name, and its values
  keep accumulating there;
* latency samples: the newest ``MAX_LATENCY_SAMPLES`` per stage, oldest dropped.

A label that is a ``datetime`` must be timezone-aware: a naive value would name
no instant and split one cut across two keys, so it is refused (``#408``).
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .logging import current_correlation, redact

METRICS_ENV = "JANUS_METRICS"

LATENCY_MS = "janus_latency_ms_total"
ERRORS = "janus_errors_total"
DATA_FRESHNESS_SECONDS = "janus_data_freshness_seconds"

KNOWN_NAMES: tuple[str, ...] = (LATENCY_MS, ERRORS, DATA_FRESHNESS_SECONDS)

#: Distinct counter keys kept before new label sets collapse into the overflow
#: bucket. One long-lived process serving many (run, entity) pairs must not grow
#: the dict without limit.
MAX_COUNTER_KEYS = 1000

#: The label that names the overflow bucket in a rendered key.
OVERFLOW_LABEL = "overflow"

#: Latency samples kept per stage; older ones are dropped so a long run cannot
#: grow the sample store without limit. A quantile is over what is retained.
MAX_LATENCY_SAMPLES = 2000

# Single-threaded only, by design: one run, one process, no lock.
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
#: Per-stage samples, each tagged with a process-wide insertion number so a
#: merged read can recover true arrival order (#618). The tag is what keeps
#: ``latency_samples(stage=None)`` from re-grouping by stage name.
_LATENCY_SAMPLES: dict[str, list[tuple[int, float]]] = {}
_LATENCY_SEQ = 0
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
    """One label value as text; an aware datetime renders in UTC, as a span does.

    A naive datetime is refused rather than printed: it names no fixed instant,
    and two callers would otherwise land the same cut on two different keys.
    """

    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(
                "label must be a timezone-aware datetime; "
                "a naive value has no fixed instant"
            )
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _key(name: str, labels: Mapping[str, Any]) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted((str(key), _label_text(value)) for key, value in labels.items()))


def increment(name: str, value: float = 1.0, **labels: Any) -> None:
    """Add ``value`` to the counter ``name`` with these labels; no-op when off.

    Correlation fields the caller is inside join the labels, so every metric
    carries ``run_id``/``entity_id``/``as_of`` without a per-call edit. A label
    passed here wins over the same field from the correlation scope.

    Past ``MAX_COUNTER_KEYS`` distinct keys a new label set is folded into one
    ``overflow="1"`` key for this metric name, so the key space stays bounded
    and no observation is silently discarded: the sum survives, the labels do
    not.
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
    if key not in _COUNTERS and len(_COUNTERS) >= MAX_COUNTER_KEYS:
        key = (name, ((OVERFLOW_LABEL, "1"),))
    _COUNTERS[key] = _COUNTERS.get(key, 0.0) + float(value)


def observe_latency(milliseconds: float, **labels: Any) -> None:
    """Add one span's duration to ``janus_latency_ms_total`` and keep a sample.

    The value accumulates: two spans of the same ``stage`` sum, so the number
    reads as the time that stage spent, not as its latest duration. The same
    duration also joins the bounded per-stage sample store that ``percentile()``
    ranks. A negative or non-numeric duration is refused, because a negative
    latency would corrupt both the sum and the quantile.
    """

    if isinstance(milliseconds, bool) or not isinstance(milliseconds, (int, float)):
        raise ValueError(f"duration_ms must be a number, got {milliseconds!r}")
    if milliseconds < 0:
        raise ValueError("duration_ms must be non-negative")
    increment(LATENCY_MS, milliseconds, **labels)
    if not metrics_enabled():
        return
    raw_stage = labels.get("stage")
    stage = _label_text(raw_stage) if raw_stage is not None else ""
    global _LATENCY_SEQ
    bucket = _LATENCY_SAMPLES.setdefault(stage, [])
    _LATENCY_SEQ += 1
    bucket.append((_LATENCY_SEQ, float(milliseconds)))
    if len(bucket) > MAX_LATENCY_SAMPLES:
        del bucket[: len(bucket) - MAX_LATENCY_SAMPLES]


def count_error(kind: str, **labels: Any) -> None:
    """Count one error under ``janus_errors_total`` with its kind."""

    increment(ERRORS, 1, kind=kind, **labels)


def observe_freshness(seconds: float, **labels: Any) -> None:
    """Count the age of the newest row seen, under ``janus_data_freshness_seconds``."""

    increment(DATA_FRESHNESS_SECONDS, seconds, **labels)


def latency_samples(*, stage: str | None = None) -> tuple[float, ...]:
    """The retained durations, oldest first; ``stage=None`` merges every stage.

    Read-only and immutable: the store is mutated only by ``observe_latency()``
    and ``reset()``.
    """

    if stage is None:
        merged = [sample for bucket in _LATENCY_SAMPLES.values() for sample in bucket]
        merged.sort(key=lambda sample: sample[0])
        return tuple(value for _seq, value in merged)
    return tuple(value for _seq, value in _LATENCY_SAMPLES.get(stage, ()))


def percentile(p: float, *, stage: str | None = None) -> float:
    """The linearly interpolated ``p``-quantile of the retained samples.

    ``p=0.5`` over ``[1, 2, 3, 4]`` is ``2.5`` and ``p=0.9`` is ``3.7`` (the
    ``numpy.quantile`` default). Pure in its inputs: no clock, no randomness, so
    two identical calls return bit-identical results. An empty sample set raises
    instead of inventing a default: absence of data must never read as a fast
    stage. ``stage=None`` merges every stage.
    """

    if isinstance(p, bool) or not isinstance(p, (int, float)):
        raise ValueError(f"p must be a number strictly between 0 and 1, got {p!r}")
    if not 0.0 < float(p) < 1.0:
        raise ValueError(f"p must be strictly between 0 and 1, got {p!r}")
    samples = latency_samples(stage=stage)
    if not samples:
        where = f" for stage {stage!r}" if stage is not None else ""
        raise ValueError(f"no latency samples{where}; a quantile needs at least one")
    ordered = sorted(samples)
    position = (len(ordered) - 1) * float(p)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    low_value = ordered[lower]
    return low_value + (ordered[upper] - low_value) * (position - lower)


@dataclass(frozen=True)
class SloResult:
    """One deterministic SLO reading: the rate, the target and whether it met it."""

    observed: float
    target: float
    met: bool


def slo(*, errors: int, total: int, target: float) -> SloResult:
    """The achievement rate ``(total - errors) / total`` against ``target``.

    Arithmetic only: the window arrives as counts from the caller, so there is
    no clock, no environment read and no network here. A zero denominator raises
    instead of reading as 100% achieved, and ``target`` outside ``(0, 1]``
    raises instead of being clamped.
    """

    for name, value in (("errors", errors), ("total", total)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer, got {value!r}")
        if value < 0:
            raise ValueError(f"{name} must be non-negative, got {value!r}")
    if total == 0:
        raise ValueError("total must be greater than zero; a zero denominator is not 100%")
    if errors > total:
        raise ValueError(f"errors must not exceed total, got errors={errors} total={total}")
    if isinstance(target, bool) or not isinstance(target, (int, float)):
        raise ValueError(f"target must be a number within (0, 1], got {target!r}")
    if not 0.0 < float(target) <= 1.0:
        raise ValueError(f"target must be within (0, 1], got {target!r}")
    observed = (total - errors) / total
    return SloResult(observed=observed, target=float(target), met=observed >= float(target))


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


def counter_map() -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """The counters as they are keyed, before rendering (#411 AC1).

    ``snapshot()`` renders keys for display; a test that pins *which* key a
    span wrote needs the tuple form, and reaching into the module global from a
    test would pin an implementation detail by accident.
    """

    return dict(_COUNTERS)


def reset() -> None:
    """Drop every counter and every latency sample; used by tests and new runs."""

    global _LATENCY_SEQ

    _COUNTERS.clear()
    _LATENCY_SAMPLES.clear()
    _LATENCY_SEQ = 0
