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
`spans.jsonl`, a bare `otel://` (the accepted spelling has no host part), or a
typo such as `banana` — is refused **by name** and degrades: one warning on
stderr per distinct cause (`invalid JANUS_TRACES value: …; accepted forms are
file:///path and otel`), tracing off, and no file, socket or extra created. The
warning is deduplicated per cause, not per process: two different bad values in
one long-lived host produce two lines, while the same failure twice stays one.

`otel` on an install without the extra is not an invalid value but an
unavailable sink, and says so: `JANUS_TRACES: otel is accepted but this install
cannot provide it: the janus-market[otel] extra is not installed`. A bare path is
a mistake, never a filename: nothing is written next to the checkout.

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

`metrics.snapshot()` is the counter read path — `name{label=value}` keys, with
`\`, `,`, `=`, `{` and `}` backslash-escaped and a newline or carriage return
rendered as the two characters `\n` / `\r`, so one key is always one line — and
`reset()` clears them. Labels are masked by the logging redactor before they are
stored.

`janus metrics` is the shell read path for that same snapshot: one
`name{label=value,...}` key per line followed by its value, or `--json` for a
sorted object with the same keys. Reading never resets the counters, and an
empty snapshot is exit `0` with no lines (`{}` under `--json`). The latency
quantile and SLO helpers are also reachable from the server's `/metrics` query
parameters (`?percentile=q` and `?slo_target=t`; see below). Nothing is pushed
anywhere.

The full loader surface, including `JANUS_LOG_LEVEL` and
`JANUS_TIMEZONE`, is in the
[environment variables table](https://github.com/HugoXK/janus/blob/main/README.md#environment-variables).

A label that is a `datetime` must be timezone-aware: a naive value names no
fixed instant, so `metrics.increment()` and `logging.correlation_stamp()` raise
`ValueError` rather than printing a second spelling of an instant nobody can
name, and one instant given as `+00:00` and as `+08:00` lands on one key. The
counter key space is capped at `metrics.MAX_COUNTER_KEYS` (1000) distinct keys:
past the cap a new label set folds into one visible `overflow="1"` key per
metric name, where its values keep accumulating, so a long-lived process stays
bounded without an observation being silently dropped.

### Latency quantiles and SLOs

`metrics.observe_latency()` keeps adding to the summed counter and also appends
the duration to a per-`stage` sample store bounded at
`metrics.MAX_LATENCY_SAMPLES` (2000), dropping the oldest first; `reset()` clears
the samples together with the counters. `metrics.percentile(p, stage=...)` sorts
the retained samples and interpolates linearly (`numpy.quantile`'s default): no
clock, no randomness, so two identical calls return bit-identical results, and
`stage=None` merges every stage. `metrics.slo(errors=..., total=..., target=...)`
returns the immutable `SloResult(observed, target, met)` from counts the caller
supplies.

Both refuse absence instead of inventing a number: `p` outside `(0, 1)`, a
negative or non-numeric duration, a quantile over an empty sample set (naming the
stage when one was given), a zero `total`, `errors > total`, and a `target`
outside `(0, 1]` all raise `ValueError`.

## Health and freshness SLOs

`GET /health` is liveness plus a data view. It returns the version, the schema
version, and a `freshness` block built from the same `ingestion_run` rows the
`sources health` command reads:

```json
{
  "status": "ok",
  "freshness": {
    "as_of": "2026-12-08T00:00:00+00:00",
    "status": "degraded",
    "sources": [
      {"source": "rss", "state": "missed", "target_hours": 24.0,
       "last_success_age_hours": 31.2},
      {"source": "tiingo", "state": "met", "target_hours": 72.0,
       "last_success_age_hours": 31.2}
    ]
  }
}
```

`state` is one of `met`, `missed`, or `insufficient`. A source with no completed
successful run is `insufficient`, never green and never red: a missing job and a
late feed are different failures. The aggregate is `degraded` if any source
missed, `unknown` if no source has enough history, and `ok` otherwise. The
targets are per source in `core/janus/data/health.py` (`FRESHNESS_SLO_HOURS`):
24 hours for `rss` and `gdelt`, 72 hours for daily price and filing sources. The
health score and the freshness SLO are deliberately separate: the score says
how the source has behaved, the SLO says whether its newest good row is current.

If the store cannot be read, `/health` stays live and reports
`freshness.status: "unknown"` with `error: "freshness_unavailable"` — a database
problem never becomes a fabricated green or a 500 on liveness.

`GET /metrics` also reports request latency (`latency_ms.p50`, `latency_ms.p95`,
and the retained sample count, capped at 2,000). The budget itself lives in
`docs/PERFORMANCE.md` and the benchmark parses that page, so the runtime figure
and the regression gate name the same threshold.

`GET /metrics` accepts two optional query parameters that append fields to the
same JSON without changing the default response (no parameters means exactly
`requests`, `errors`, `by_path`, `uptime_seconds` and `latency_ms`):

- `?percentile=q` with finite `0 < q < 1` adds `percentile: {"q": q,
  "value_ms": v}`, interpolated linearly (`(n-1)*q`) over the retained server
  request durations. With no samples `value_ms` is `null`, never `0`.
- `?slo_target=t` with finite `0 < t <= 1` adds `slo: {"target": t,
  "observed": (requests-errors)/requests, "met": observed >= t, "requests": n,
  "errors": e}`. With zero requests both `observed` and `met` are `null`.
- Both may be combined. A non-number, empty value, `NaN`/`Infinity`, or an
  out-of-range value makes the whole request `400` with
  `{"error": "invalid_query", "parameter": "percentile"|"slo_target"}`.
- Reading these never resets counters or samples, and `/metrics` remains
  unauthenticated; the `/metrics` request still counts in `by_path`.

## Failure path

An exporter that cannot be reached degrades to no export after one warning and
never fails the run it observes. That covers misconfiguration too, not only an
unreachable sink: an invalid `JANUS_TRACES` value or a missing `[otel]` extra
warns once and installs the null sink, and the command keeps its normal exit
code. A failure that happens after a span was opened ends that span before the
null sink goes in, so the host SDK never sees a start without an end. Tokens are masked by the logging redactor
before they reach a span or a log record; no personal data is logged.
