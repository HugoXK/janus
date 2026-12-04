# Observability: logs, traces, metrics

Debugging a long run needs more than print statements. Janus emits three
independent signals, and all three are local by default: nothing here opens a
socket, and the base install has no OpenTelemetry dependency.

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
`ended_at`, `duration_ms`, `status` and `attributes`. `as_of` is stamped in one
sortable form — UTC, always with an offset — from an aware datetime or an
ISO-8601 string that carries an offset, so spans for the same instant never sort
apart. A naive datetime or an offset-less string is refused (`as_of must be
timezone-aware`): guessing a zone would invent an instant. Each stage opens one span
(`demo` → `ingest`, `forecast`, `review`), so nesting and the cut an answer was
pinned to are both readable from the file alone. A span is written when it
closes, so children appear before their parent.

Two entry points can be called with no surrounding scope, so they open it
themselves and fill only the fields a caller did not: `PredictionLedger.record`
(a `forecast` span; `entity_id` comes from the prediction's thesis) and
`debrief_prediction` (a `review` span; `as_of` comes from the settled
prediction). A caller's own scope wins, which is why the demo's span and metric
keys are unchanged.

`JANUS_TRACES` accepts exactly two forms: `file:///path` writes JSON lines to that
local file, and `otel` hands the spans to an OpenTelemetry SDK the *host* has
configured (optional extra: `pip install janus-market[otel]`). Janus never
installs an exporter, and `otel://host` only names a collector, so it is refused
rather than silently rewritten.

Every other value — `http://`, `https://`, `otlp://`, a bare path such as
`spans.jsonl`, or a typo such as `banana` — is refused **by name** and degrades:
one warning on stderr (`invalid JANUS_TRACES value: …; accepted forms are
file:///path and otel`), tracing off, and no file, socket or extra created. So is
`otel` on an install without the extra (`otel sink requested but the
janus-market[otel] extra is not installed`). A bare path is a mistake, never a
filename: nothing is written next to the checkout.

Tracing off changes nothing: no file, no socket, and `janus demo` output is
byte-identical to the golden file in `tests/golden/demo.txt`.

## Metrics

Metrics are opt-in and in-process:

```sh
JANUS_METRICS=1 janus demo   # counters stay in the process
```

Three counters are fixed by name: `janus_latency_ms_total` (cumulative
milliseconds per span `stage`, summed over that stage's spans — a total, not the
latest duration), `janus_errors_total` (a failed stage, labelled `stage` and
`kind`), and `janus_data_freshness_seconds` (the age of the newest visible row at
the cut). Every key also carries the correlation of its scope (`run_id`,
`entity_id`, `as_of`), and a span passes its own resolved provenance to the metric
it records, so a span given `as_of=` as an attribute still lands on a key that
names the instant.

`metrics.snapshot()` is the only read path today — `name{label=value}` keys, with
`\`, `,`, `=`, `{` and `}` backslash-escaped and a newline or carriage return
rendered as the two characters `\n` / `\r`, so one key is always one line — and
`reset()` clears them. Labels are masked by the logging redactor before they are
stored. There is no `janus metrics` CLI yet. Nothing is pushed anywhere.

## Failure path

An exporter that cannot be reached degrades to no export after one warning and
never fails the run it observes. That covers misconfiguration too, not only an
unreachable sink: an invalid `JANUS_TRACES` value or a missing `[otel]` extra
warns once and installs the null sink, and the command keeps its normal exit
code. A failure that happens after a span was opened ends that span before the
null sink goes in, so the host SDK never sees a start without an end. Tokens are masked by the logging redactor
before they reach a span or a log record; no personal data is logged.
