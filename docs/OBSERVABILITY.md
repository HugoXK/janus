# Observability: logs, traces, metrics

Debugging a long run needs more than print statements. Janus emits structured
logs and spans, and both are local: nothing here opens a socket, and the base
install has no OpenTelemetry dependency.

## Structured logs

`core/janus/logging.py` already writes one record per event with `event` plus the
correlation fields of the current run (`run_id`, `entity_id`, `as_of`). The demo
emits `demo.completed` inside its correlation scope, so a record can be tied back
to the run it came from. Every field passes through `redact` before it is logged.

## Traces

Tracing is off unless `JANUS_TRACES` names a sink:

```sh
JANUS_TRACES=file:///tmp/spans.jsonl janus demo
```

The file sink appends one JSON object per span: `trace_id`, `span_id`,
`parent_span_id`, `name`, `run_id`, `entity_id`, `as_of`, `started_at`,
`ended_at`, `duration_ms`, `status` and `attributes`. Each stage opens one span
(`demo` → `ingest`, `forecast`, `review`), so nesting and the cut an answer was
pinned to are both readable from the file alone. A span is written when it
closes, so children appear before their parent.

`JANUS_TRACES=otel` hands the spans to an OpenTelemetry SDK the *host* has
configured (optional extra: `pip install janus-market[otel]`). Janus never
installs an exporter; an install without the extra refuses that sink by name.
`http://`, `https://` and `otlp://` sinks are refused as well: the offline loop
does not push traces to a collector.

Tracing off changes nothing: no file, no socket, and `janus demo` output is
byte-identical to the golden file in `tests/golden/demo.txt`.

## Failure path

An exporter that cannot be reached degrades to no export after one warning and
never fails the run it observes. Tokens are masked by the logging redactor
before they reach a span or a log record; no personal data is logged.
