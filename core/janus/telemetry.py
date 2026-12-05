"""Spans and traces for one Janus run (#57, JAN-092).

A span is one bounded piece of work — ingest, forecast, review — carrying the
correlation the rest of the repo already uses: ``run_id``, ``entity_id`` and the
``as_of`` the work was pinned to, so a provenance question can be answered from
traces alone.

Tracing is off unless ``JANUS_TRACES`` names a sink. With it off nothing is
written, no file is opened and no socket is created; ``janus demo`` output stays
byte-identical. With it set to ``file:///path`` one JSON object per span is
appended, so the offline loop keeps working with no SDK and no network.
``JANUS_TRACES=otel`` hands the spans to an OpenTelemetry SDK the *host* has
configured instead (optional extra ``[otel]``); this module never installs one
itself, so an install without the extra refuses that sink by name.

Every attribute goes through ``logging.redact`` before it is written: a token in
the environment can reach a log record, but it cannot reach a span.

Closing a span also feeds the opt-in metrics: its duration is counted as
``janus_latency_ms_total{stage=<name>}`` and a raised exception as
``janus_errors_total{stage=<name>,kind=<exception>}``. Those keys carry the same
``run_id``/``entity_id``/``as_of`` as the span, because ``metrics.increment``
merges the active correlation scope. One stage is therefore one span and one
latency observation, and a failed stage is visible in either view.

An exporter that fails is disabled after one warning. Telemetry never fails the
run it observes.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from . import metrics
from .logging import current_correlation, redact

TRACES_ENV = "JANUS_TRACES"
LOGGER_NAME = "janus.telemetry"

_SPAN_STACK: ContextVar[tuple[dict[str, Any], ...]] = ContextVar(
    "janus_span_stack", default=()
)
_TRACE_ID: ContextVar[Optional[str]] = ContextVar("janus_trace_id", default=None)
_EXPORTER: list[Optional["_Exporter"]] = []
_WARNED: list[bool] = []


class _Exporter:
    """Where finished span records go. One method, so a sink stays trivial."""

    def emit(self, record: Mapping[str, Any]) -> None:  # pragma: no cover - base
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - base
        return None


class _NullExporter(_Exporter):
    """The default: tracing off, nothing opened, nothing written."""

    def emit(self, record: Mapping[str, Any]) -> None:
        return None


class _FileExporter(_Exporter):
    """Append one JSON object per span to a local file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any = None

    def emit(self, record: Mapping[str, Any]) -> None:
        if self._handle is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("a", encoding="utf-8")
        self._handle.write(json.dumps(dict(record), sort_keys=True, default=str) + "\n")
        self._handle.flush()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


class _OtelExporter(_Exporter):
    """Forward spans to the OpenTelemetry SDK the host configured (``[otel]``)."""

    def __init__(self) -> None:
        try:
            from opentelemetry import trace as otel_trace
        except ImportError as exc:
            raise ValueError(
                "otel sink requested but the janus-market[otel] extra is not installed"
            ) from exc
        self._trace = otel_trace
        self.tracer = otel_trace.get_tracer("janus")
        self._open: list[Any] = []

    def start(self, name: str, attributes: Mapping[str, Any]) -> None:
        parent = self._open[-1] if self._open else None
        context = self._trace.set_span_in_context(parent) if parent is not None else None
        shaped = {
            key: value if isinstance(value, (bool, int, float, str)) else str(value)
            for key, value in attributes.items()
        }
        self._open.append(self.tracer.start_span(name, context=context, attributes=shaped))

    def emit(self, record: Mapping[str, Any]) -> None:
        # Spans close in reverse order of opening, so the newest open one ends here.
        if not self._open:
            return
        span = self._open.pop()
        span.set_attribute("janus.status", str(record.get("status", "")))
        if record.get("duration_ms") is not None:
            span.set_attribute("janus.duration_ms", float(record["duration_ms"]))
        span.end()

    def close(self) -> None:
        while self._open:
            self._open.pop().end()


def _refuse(detail: str) -> _Exporter:
    """Warn once, in one line, and hand back the null sink (#400 AC1/AC2).

    A misconfiguration is not allowed to end the run the telemetry observes, so
    every invalid value degrades here instead of raising out of the CLI.
    """

    if not _WARNED:
        _WARNED.append(True)
        logging.getLogger(LOGGER_NAME).warning(
            "invalid JANUS_TRACES value: %s; accepted forms are file:///path and otel",
            detail,
        )
    return _NullExporter()


def _exporter_from(value: Optional[str]) -> _Exporter:
    """Build the sink named by ``JANUS_TRACES``; empty means off."""

    if not value:
        return _NullExporter()
    text = str(value).strip()
    if text.startswith("file://"):
        path = text[len("file://") :]
        if not path:
            return _refuse("file:// needs a path")
        return _FileExporter(Path(path))
    if text in {"otel", "otel://"}:
        try:
            return _OtelExporter()
        except ValueError as exc:
            return _refuse(str(exc))
    if text.startswith("otel://"):
        return _refuse(
            "otel stays in-process; configure the exporter in the host application "
            "instead of naming a collector"
        )
    if text.startswith(("http://", "https://", "otlp://")):
        return _refuse(
            "does not push to a network endpoint; use file:///path for the local exporter"
        )
    return _refuse(f"{text!r} names no sink")


def configure_traces(value: Optional[str] = None) -> bool:
    """Install the sink for ``value`` (default: the environment). True if on."""

    raw = os.environ.get(TRACES_ENV) if value is None else value
    close_traces()
    exporter = _exporter_from(raw)
    _EXPORTER.clear()
    _EXPORTER.append(exporter)
    _WARNED.clear()
    return not isinstance(exporter, _NullExporter)


def close_traces() -> None:
    """Flush and forget the current sink; safe to call when tracing is off."""

    if not _EXPORTER:
        return
    exporter = _EXPORTER[0]
    if exporter is not None:
        try:
            exporter.close()
        except OSError:  # pragma: no cover - close failures are not actionable
            pass
    _EXPORTER.clear()


def traces_enabled() -> bool:
    """Whether a sink is installed and not disabled by a write failure."""

    if not _EXPORTER:
        configure_traces()
    return bool(_EXPORTER) and not isinstance(_EXPORTER[0], _NullExporter)


def current_span_id() -> Optional[str]:
    stack = _SPAN_STACK.get()
    return stack[-1]["span_id"] if stack else None


def current_trace_id() -> Optional[str]:
    return _TRACE_ID.get()


def _emit(record: dict[str, Any]) -> None:
    if not _EXPORTER:
        configure_traces()
    exporter = _EXPORTER[0] if _EXPORTER else None
    if exporter is None or isinstance(exporter, _NullExporter):
        return
    try:
        exporter.emit(record)
    except Exception as exc:  # noqa: BLE001 - telemetry never fails the run
        _disable(exc)


def _disable(exc: Exception) -> None:
    if not _WARNED:
        _WARNED.append(True)
        logging.getLogger(LOGGER_NAME).warning(
            "trace exporter disabled after an error: %s", exc
        )
    # End whatever the failing exporter already opened; the OTel host sees a
    # closed span instead of one that started and never finished (#400 AC5).
    current = _EXPORTER[0] if _EXPORTER else None
    if current is not None:
        try:
            current.close()
        except Exception:  # noqa: S110, BLE001  # a dying exporter may fail to close
            pass
    _EXPORTER.clear()
    _EXPORTER.append(_NullExporter())


def _stamp_as_of(value: Any) -> Any:
    """One sortable spelling for every `as_of` shape (#400 AC8).

    An aware datetime, or an ISO-8601 string that carries an offset, is stamped
    in UTC so spans for one instant never sort apart. A naive value is refused
    rather than coerced: guessing the zone would invent an instant.
    """

    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return value
        return _stamp_as_of(parsed)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            # Never invent an instant: a naive `as_of` is a caller bug, and every
            # other boundary in the tree refuses it (Lead ruling on #400/#408).
            raise ValueError("as_of must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat()
    return value


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[dict[str, Any]]:
    """Open a span around a block and emit it when the block ends.

    ``run_id``, ``entity_id`` and ``as_of`` come from the correlation scope when
    they are not passed here, so a caller only names the stage. A span opened
    inside another span becomes its child, and a raised exception is recorded on
    the span before it propagates unchanged.
    """

    enabled = traces_enabled()
    trace_id = _TRACE_ID.get() or uuid.uuid4().hex
    parent = None if not enabled else current_span_id()
    stack = _SPAN_STACK.get()
    span_id = uuid.uuid4().hex[:16]
    correlation = current_correlation()
    shared = {
        "run_id": attributes.pop("run_id", None) or correlation.get("run_id"),
        "entity_id": attributes.pop("entity_id", None) or correlation.get("entity_id"),
        "as_of": attributes.pop("as_of", None) or correlation.get("as_of"),
    }
    shared["as_of"] = _stamp_as_of(shared["as_of"])
    payload = redact({**shared, **{key: value for key, value in attributes.items()}})

    if enabled and isinstance(_EXPORTER[0] if _EXPORTER else None, _OtelExporter):
        try:
            _EXPORTER[0].start(name, payload)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - telemetry never fails the run
            _disable(exc)

    token = _SPAN_STACK.set(stack + ({"span_id": span_id},))
    trace_token = _TRACE_ID.set(trace_id)
    started = _now()
    record: dict[str, Any] = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent,
        "name": name,
        **{key: payload[key] for key in ("run_id", "entity_id", "as_of")},
        "attributes": {
            key: value
            for key, value in payload.items()
            if key not in {"run_id", "entity_id", "as_of"}
        },
        "started_at": started.isoformat(),
        "status": "ok",
    }
    error_kind: Optional[str] = None
    try:
        yield record
    except BaseException as exc:
        error_kind = type(exc).__name__
        record["status"] = f"error:{error_kind}"
        record["attributes"] = redact(
            {**record["attributes"], "error": str(exc)}
        )
        raise
    finally:
        finished = _now()
        duration_ms = round((finished - started).total_seconds() * 1000, 3)
        record["ended_at"] = finished.isoformat()
        record["duration_ms"] = duration_ms
        _SPAN_STACK.reset(token)
        _TRACE_ID.reset(trace_token)
        # Metrics are independent of the sink: they work with tracing off. The
        # span's own resolved provenance goes with them, so a caller that passes
        # ``as_of=`` as an attribute gets it on the metric even with no scope.
        provenance = {
            key: record[key]
            for key in ("run_id", "entity_id", "as_of")
            if record.get(key) is not None
        }
        metrics.observe_latency(duration_ms, stage=name, **provenance)
        if error_kind is not None:
            metrics.count_error(error_kind, stage=name, **provenance)
        if enabled:
            _emit(record)


def read_spans(path: Path) -> list[dict[str, Any]]:
    """Read a span file written by the local exporter; empty when absent."""

    target = Path(path)
    if not target.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows
