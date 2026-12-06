"""Telemetry tests (#57, JAN-092).

Four contracts: the demo emits one span per stage under one trace, tracing off
changes nothing, metrics are off unless ``JANUS_METRICS`` opts in and their
counters never leave the process, and neither logs nor spans carry a secret that
was in the environment.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus import metrics
from janus.cli import app
from janus.demo import run_demo
from janus.logging import correlation_scope, log_event
from janus import telemetry
from janus.memory.store import JanusStore
from janus.telemetry import (
    close_traces,
    configure_traces,
    current_span_id,
    read_spans,
    span,
    traces_enabled,
)

runner = CliRunner()
STAGES = ("ingest", "forecast", "review")

# Built at runtime so the secret scanner does not treat these as committed
# credentials (the same convention as tests/test_logging.py).
_FAKE_TOKEN = "tok_" + "z" * 24


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JANUS_TRACES", raising=False)
    monkeypatch.delenv("JANUS_METRICS", raising=False)
    close_traces()
    metrics.reset()
    yield
    close_traces()
    metrics.reset()


def _spans(tmp_path: Path) -> list[dict]:
    return read_spans(tmp_path / "spans.jsonl")


def test_the_demo_emits_one_span_per_stage_under_one_trace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")

    run_demo()
    capsys.readouterr()

    rows = _spans(tmp_path)
    by_name = {row["name"]: row for row in rows}
    assert set(by_name) == {"demo", *STAGES}

    root = by_name["demo"]
    assert root["parent_span_id"] is None
    assert len({row["trace_id"] for row in rows}) == 1
    for stage in STAGES:
        row = by_name[stage]
        assert row["parent_span_id"] == root["span_id"], stage
        assert row["trace_id"] == root["trace_id"]
        assert row["run_id"] and row["entity_id"] == "ACME"
        assert row["as_of"] == "2026-01-15T00:00:00+00:00"
        assert row["status"] == "ok"
        assert row["duration_ms"] >= 0.0
        assert set(row) >= {"started_at", "ended_at", "attributes"}


def test_span_file_is_one_json_object_per_line(tmp_path: Path) -> None:
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")
    with span("outer", as_of="2026-01-15T00:00:00+00:00"):
        with span("inner"):
            pass

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    by_name = {json.loads(line)["name"]: json.loads(line) for line in lines}
    # A span is emitted when it closes, so the child lands before its parent.
    assert by_name["outer"]["parent_span_id"] is None
    assert by_name["inner"]["parent_span_id"] == by_name["outer"]["span_id"]
    assert current_span_id() is None


def test_tracing_off_writes_nothing_and_opens_no_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("tracing off must not open a socket")

    monkeypatch.setattr("socket.socket", _no_socket)
    assert traces_enabled() is False

    run_demo()
    assert list(tmp_path.iterdir()) == []


def test_demo_output_is_byte_identical_with_tracing_off(
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_demo()
    plain = capsys.readouterr().out
    golden = (Path(__file__).parent / "golden" / "demo.txt").read_text()
    # Byte-identical, so the name is true: no strip() to hide whitespace drift.
    assert plain == golden


def test_a_network_sink_is_refused_by_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refused by name, but through the degrade path: telemetry never ends a run."""

    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    assert configure_traces("https://collector.example/v1/traces") is False
    assert traces_enabled() is False
    messages = [row.getMessage() for row in caplog.records]
    assert len(messages) == 1
    assert "does not push to a network endpoint" in messages[0]


def test_metric_keys_carry_the_correlation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F1: a metric key answers a provenance question without the trace file."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")
    # 08:00 at +08:00 is 00:00 UTC: the span and the key must spell one instant.
    cut = datetime(2026, 1, 15, 8, tzinfo=timezone(timedelta(hours=8)))

    with correlation_scope(run_id="run-1", entity_id="ACME", as_of=cut):
        with span("forecast"):
            pass
    close_traces()
    metrics.reset()

    with correlation_scope(run_id="run-1", entity_id="ACME", as_of=cut):
        metrics.observe_latency(12.5, stage="forecast")

    assert metrics.snapshot() == {
        "janus_latency_ms_total{as_of=2026-01-15T00:00:00+00:00,"
        "entity_id=ACME,run_id=run-1,stage=forecast}": 12.5
    }
    (record,) = read_spans(path)
    assert record["as_of"] == "2026-01-15T00:00:00+00:00"


def test_metric_label_values_are_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    """F2: two counters differing only in label shape must not render alike."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()

    metrics.increment("janus_custom_total", 1, reason="a,b=c}d\\e")
    metrics.increment("janus_custom_total", 1, a="1,b=2")
    metrics.increment("janus_custom_total", 1, a="1", b="2")

    assert metrics.snapshot() == {
        "janus_custom_total{reason=a\\,b\\=c\\}d\\\\e}": 1.0,
        "janus_custom_total{a=1\\,b\\=2}": 1.0,
        "janus_custom_total{a=1,b=2}": 1.0,
    }


def test_a_newline_in_a_label_cannot_forge_a_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5: one rendered key must stay one line, whatever the value holds."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    metrics.increment(metrics.ERRORS, 1, entity_id="ACME\nsynthetic 999999\r\nx")

    rendered = metrics.snapshot()
    (key,) = rendered
    assert "\n" not in key and "\r" not in key
    assert key == "janus_errors_total{entity_id=ACME\\nsynthetic 999999\\r\\nx}"


def test_a_span_attribute_reaches_its_own_metric(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F6: provenance given to span() reaches the metric that span records."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")
    cut = datetime(2026, 1, 15, 8, tzinfo=timezone(timedelta(hours=8)))

    with span("forecast", as_of=cut, target="direction"):
        pass
    close_traces()

    (record,) = read_spans(path)
    (key,) = metrics.snapshot()
    assert record["as_of"] == "2026-01-15T00:00:00+00:00"
    assert key == (
        "janus_latency_ms_total{as_of=2026-01-15T00:00:00+00:00,stage=forecast}"
    )


def test_the_span_attribute_wins_over_the_ambient_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F6: the metric a span emits names the span's instant, not the scope's."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")
    scope_cut = datetime(2026, 1, 15, tzinfo=timezone.utc)
    span_cut = datetime(2026, 3, 1, tzinfo=timezone.utc)

    with correlation_scope(as_of=scope_cut):
        with span("forecast", as_of=span_cut):
            pass
    close_traces()

    (record,) = read_spans(path)
    (key,) = metrics.snapshot()
    assert record["as_of"] == "2026-03-01T00:00:00+00:00"
    assert key == (
        "janus_latency_ms_total{as_of=2026-03-01T00:00:00+00:00,stage=forecast}"
    )


def test_a_caller_label_still_wins_over_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The span case must not stop an explicit label winning for other callers."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    scope_cut = datetime(2026, 1, 15, tzinfo=timezone.utc)
    label_cut = datetime(2026, 3, 1, tzinfo=timezone.utc)

    with correlation_scope(as_of=scope_cut):
        metrics.observe_latency(1.0, stage="ingest", as_of=label_cut)

    assert metrics.snapshot() == {
        "janus_latency_ms_total{as_of=2026-03-01T00:00:00+00:00,stage=ingest}": 1.0
    }


def test_a_token_in_a_metric_label_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F7: a label carrying a credential is masked before it is stored."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()

    with correlation_scope(api_key=_FAKE_TOKEN):
        metrics.increment("janus_custom_total", 1, stage="review")

    rendered = json.dumps(metrics.snapshot())
    assert _FAKE_TOKEN not in rendered
    assert "***" in rendered


def test_metrics_are_off_until_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    assert metrics.metrics_enabled() is False
    metrics.increment(metrics.ERRORS, kind="import")
    assert metrics.snapshot() == {}

    monkeypatch.setenv("JANUS_METRICS", "1")
    assert metrics.metrics_enabled() is True
    metrics.observe_latency(12.5, stage="forecast")
    metrics.count_error("stale", entity="ACME")
    metrics.observe_freshness(90.0, entity="ACME")

    snapshot = metrics.snapshot()
    assert snapshot["janus_latency_ms_total{stage=forecast}"] == 12.5
    assert snapshot["janus_errors_total{entity=ACME,kind=stale}"] == 1.0
    assert snapshot["janus_data_freshness_seconds{entity=ACME}"] == 90.0
    assert metrics.KNOWN_NAMES == (
        metrics.LATENCY_MS,
        metrics.ERRORS,
        metrics.DATA_FRESHNESS_SECONDS,
    )


def test_metrics_never_reach_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("metrics must stay in-process")

    monkeypatch.setenv("JANUS_METRICS", "1")
    monkeypatch.setattr("socket.socket", _no_socket)
    metrics.reset()

    run_demo()
    snapshot = metrics.snapshot()
    for stage in ("demo", *STAGES):
        assert any(
            key.startswith("janus_latency_ms_total{") and f"stage={stage}" in key
            for key in snapshot
        )
    freshness = {
        key: value
        for key, value in snapshot.items()
        if key.startswith("janus_data_freshness_seconds{")
    }
    # The newest visible price is one day before the cut.
    assert list(freshness.values()) == [86400.0]
    # The demo's correlation reaches the key, so provenance needs no trace file.
    (freshness_key,) = freshness
    assert "as_of=2026-01-15T00:00:00+00:00" in freshness_key
    assert "entity_id=ACME" in freshness_key
    assert "run_id=" in freshness_key


def test_a_failing_span_counts_one_local_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JANUS_METRICS", "1")

    with pytest.raises(RuntimeError):
        with span("review"):
            raise RuntimeError("boom")

    snapshot = metrics.snapshot()
    assert snapshot["janus_errors_total{kind=RuntimeError,stage=review}"] == 1.0
    assert "janus_latency_ms_total{stage=review}" in snapshot


def test_a_token_in_the_environment_reaches_neither_logs_nor_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("JANUS_TOKEN_FOR_THE_TEST", _FAKE_TOKEN)
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")

    with caplog.at_level(logging.INFO, logger="janus"):
        log_event("test.token", token=os.environ["JANUS_TOKEN_FOR_THE_TEST"])
        with correlation_scope(run_id="run-1", entity_id="ACME"), span(
            "leaky", authorization=f"Bearer {_FAKE_TOKEN}"
        ):
            log_event("test.inside", api_key=os.environ["JANUS_TOKEN_FOR_THE_TEST"])

    logged = "\n".join(record.getMessage() for record in caplog.records)
    written = "\n".join(
        json.dumps(json.loads(line), sort_keys=True)
        for line in path.read_text(encoding="utf-8").splitlines()
    )
    assert _FAKE_TOKEN not in logged
    assert _FAKE_TOKEN not in written
    # The token is not merely absent: the shape is masked where it was passed.
    assert "***" in logged or "***" in written


def test_the_cli_demo_writes_spans(tmp_path: Path) -> None:
    path = tmp_path / "spans.jsonl"
    env = {"JANUS_TRACES": f"file://{path}"}
    result = runner.invoke(app, ["demo"], env=env)
    assert result.exit_code == 0, result.output

    rows = read_spans(path)
    assert {row["name"] for row in rows} == {"demo", *STAGES}


def test_an_unwritable_sink_warns_once_and_does_not_fail_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    configure_traces(f"file://{blocker / 'spans.jsonl'}")

    with caplog.at_level(logging.WARNING, logger="janus.telemetry"):
        run_demo()
        run_demo()
        with span("after"):
            pass

    capsys.readouterr()
    warnings = [
        record for record in caplog.records if "trace exporter disabled" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert traces_enabled() is False


def test_spans_are_readable_from_a_subprocess(tmp_path: Path) -> None:
    path = tmp_path / "spans.jsonl"
    env = {
        **os.environ,
        "JANUS_TRACES": f"file://{path}",
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "core"),
    }
    completed = subprocess.run(
        [sys.executable, "-c", "from janus.demo import run_demo; run_demo()"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert {row["name"] for row in read_spans(path)} == {"demo", *STAGES}


def test_the_demo_emits_a_structured_log_with_correlation(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.INFO, logger="janus")

    run_demo()
    capsys.readouterr()

    events = [record.janus for record in caplog.records if hasattr(record, "janus")]
    done = next(event for event in events if event["event"] == "demo.completed")
    assert done["run_id"]
    assert done["entity_id"] == "ACME"
    assert done["as_of"] == "2026-01-15T00:00:00+00:00"


class _FakeOtelSpan:
    def __init__(self, name: str, parent: object, attributes: dict) -> None:
        self.name = name
        self.parent = parent
        self.attributes = dict(attributes)
        self.ended = False

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value

    def end(self) -> None:
        self.ended = True


class _FakeTracer:
    def __init__(self) -> None:
        self.spans: list[_FakeOtelSpan] = []

    def start_span(self, name, context=None, attributes=None):
        parent = context["parent"] if context else None
        span = _FakeOtelSpan(name, parent, attributes or {})
        self.spans.append(span)
        return span


def _install_fake_otel(monkeypatch: pytest.MonkeyPatch, tracer: _FakeTracer) -> None:
    package = types.ModuleType("opentelemetry")
    trace_module = types.ModuleType("opentelemetry.trace")
    trace_module.get_tracer = lambda name: tracer
    trace_module.set_span_in_context = lambda span: {"parent": span}
    package.trace = trace_module
    monkeypatch.setitem(sys.modules, "opentelemetry", package)
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", trace_module)


def test_the_otel_sink_hands_spans_to_the_host_sdk(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tracer = _FakeTracer()
    _install_fake_otel(monkeypatch, tracer)
    assert configure_traces("otel") is True

    run_demo()
    capsys.readouterr()

    assert [span.name for span in tracer.spans] == ["demo", *STAGES]
    demo, ingest = tracer.spans[0], tracer.spans[1]
    assert ingest.parent is demo
    assert all(span.ended for span in tracer.spans)
    assert demo.attributes["entity_id"] == "ACME"
    assert demo.attributes["as_of"] == "2026-01-15T00:00:00+00:00"
    assert demo.attributes["janus.status"] == "ok"
    # The OTel path does not switch metrics on.
    assert metrics.snapshot() == {}


def test_the_otel_sink_names_the_missing_extra(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#400 AC2: a missing extra degrades like a misconfiguration, not a crash."""

    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    caplog.set_level(logging.WARNING, logger="janus.telemetry")

    assert configure_traces("otel") is False
    assert traces_enabled() is False
    warnings = [row for row in caplog.records if "janus-market[otel]" in row.getMessage()]
    assert len(warnings) == 1
    assert "not installed" in warnings[0].getMessage()


def _recorded_forecast(store, as_of: datetime):
    from janus.forecast.ledger import PredictionLedger
    from janus.thesis.tracker import ThesisTracker

    thesis = ThesisTracker(store).create(
        entity_id="ACME", statement="...", horizon="1M", as_of=as_of
    )
    ledger = PredictionLedger(store)
    prediction = ledger.record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=as_of,
        model_version="logit-v1",
        features_hash="features",
        probability=0.7,
    )
    ledger.settle(
        prediction.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=as_of,
        score=1.0,
    )
    return prediction


def test_a_standalone_forecast_span_carries_run_id_and_entity_id(
    tmp_path: Path,
) -> None:
    """#57 residual: the ledger opens the scope itself when nobody did."""

    from janus.logging import current_correlation

    assert current_correlation() == {}
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")
    as_of = datetime(2026, 1, 15, tzinfo=timezone.utc)

    _recorded_forecast(JanusStore(":memory:"), as_of)
    close_traces()

    (record,) = read_spans(path)
    assert record["name"] == "forecast"
    assert record["as_of"] == "2026-01-15T00:00:00+00:00"
    assert record["entity_id"] == "ACME"
    assert record["run_id"]


def test_a_standalone_review_span_carries_run_id_and_entity_id(
    tmp_path: Path,
) -> None:
    """#57 residual: the debrief entry point opens the scope for its span."""

    from janus.logging import current_correlation
    from janus.review.debrief import debrief_prediction

    assert current_correlation() == {}
    path = tmp_path / "spans.jsonl"
    configure_traces(f"file://{path}")
    as_of = datetime(2026, 1, 15, tzinfo=timezone.utc)
    store = JanusStore(":memory:")
    prediction = _recorded_forecast(store, as_of)

    debrief_prediction(
        store,
        prediction_id=prediction.id,
        features={"rsi_14": 70.0, "trend": 0.2, "breadth": 0.7},
        regime="risk-on",
    )
    close_traces()

    by_name = {record["name"]: record for record in read_spans(path)}
    review = by_name["review"]
    assert review["as_of"] == "2026-01-15T00:00:00+00:00"
    assert review["entity_id"] == "ACME"
    assert review["run_id"]
    # The forecast written just before it is a separate run, not the review's.
    assert review["run_id"] != by_name["forecast"]["run_id"]


def test_the_scope_spells_an_aware_cut_in_utc() -> None:
    """The review span has no attribute of its own, so the scope must be UTC."""

    from janus.logging import correlation_stamp

    cut = datetime(2026, 1, 15, 8, tzinfo=timezone(timedelta(hours=8)))
    assert correlation_stamp(cut) == "2026-01-15T00:00:00+00:00"


def test_an_ambient_scope_wins_over_the_entry_point_defaults() -> None:
    """A caller that already scoped the run keeps its run_id in the demo."""

    from janus.logging import current_correlation, inherit_correlation

    with correlation_scope(
        run_id="run-1", entity_id="ACME", as_of="2026-01-15T00:00:00+00:00"
    ):
        with inherit_correlation(
            run_id="run-2", entity_id="OTHER", as_of="2026-03-01T00:00:00+00:00"
        ):
            assert current_correlation() == {
                "run_id": "run-1",
                "entity_id": "ACME",
                "as_of": "2026-01-15T00:00:00+00:00",
            }
def test_an_otel_collector_url_is_refused(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    assert configure_traces("otel://collector.example:4317") is False
    assert traces_enabled() is False
    assert "stays in-process" in caplog.records[-1].getMessage()


def test_a_mistyped_sink_warns_once_and_opens_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#400 AC1: `JANUS_TRACES=banana` is a typo, not a filename."""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JANUS_TRACES", "banana")
    caplog.set_level(logging.WARNING, logger="janus.telemetry")

    assert traces_enabled() is False
    assert list(tmp_path.iterdir()) == []
    warnings = [row for row in caplog.records if "invalid JANUS_TRACES value" in row.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "banana" in message
    assert "file://" in message and "otel" in message

    run_demo()  # exits normally with tracing off
    assert list(tmp_path.iterdir()) == []


def test_a_bare_path_is_not_a_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JANUS_TRACES", "spans.jsonl")

    assert traces_enabled() is False
    assert not (tmp_path / "spans.jsonl").exists()


def test_the_cli_demo_survives_a_mistyped_sink(tmp_path: Path) -> None:
    """AC1 exit code: the command keeps its normal rc with a bad value."""

    env = {**os.environ, "JANUS_TRACES": "banana"}
    result = subprocess.run(
        [sys.executable, "-m", "janus", "demo"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "invalid JANUS_TRACES value" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_a_failed_otel_start_ends_the_span_it_opened(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#400 AC5/F4: the failure path must not leave a started span behind."""

    class _ExplodingTracer(_FakeTracer):
        def start_span(self, name, context=None, attributes=None):
            if self.spans:
                raise RuntimeError("host sdk exploded")
            return super().start_span(name, context, attributes)

    tracer = _ExplodingTracer()
    _install_fake_otel(monkeypatch, tracer)
    caplog.set_level(logging.WARNING, logger="janus.telemetry")

    configure_traces("otel")
    with telemetry.span("outer"):
        with telemetry.span("inner"):
            pass

    assert [span.name for span in tracer.spans] == ["outer"]
    assert tracer.spans[0].ended is True
    assert telemetry.traces_enabled() is False
    assert any("disabled after an error" in row.getMessage() for row in caplog.records)


def test_as_of_stamps_one_sortable_form_for_every_accepted_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#400 AC8/#411 AC4: aware and string spellings of one instant serialise
    alike, and the rows sort as instants rather than as text."""

    path = tmp_path / "spans.jsonl"
    monkeypatch.setenv("JANUS_TRACES", f"file://{path}")
    telemetry.configure_traces()

    early = datetime(2026, 1, 10, 0, 0, tzinfo=timezone.utc)
    # `early` in two other spellings (a +02:00 offset and a Z string), then a
    # different instant. Sorting the stamps must keep the two spellings of one
    # instant adjacent and before the later one.
    for as_of in (early, "2026-01-10T02:00:00+02:00", "2026-01-10T01:00:00Z"):
        with telemetry.span("stamp", as_of=as_of):
            pass
    telemetry.close_traces()

    stamps = [json.loads(line)["as_of"] for line in path.read_text().splitlines()]
    assert stamps[:2] == ["2026-01-10T00:00:00+00:00"] * 2
    assert sorted(stamps) == [
        "2026-01-10T00:00:00+00:00",
        "2026-01-10T00:00:00+00:00",
        "2026-01-10T01:00:00+00:00",
    ]


def test_a_naive_as_of_is_refused_not_coerced() -> None:
    """#400/#408: guessing a zone would invent an instant."""

    for as_of in (datetime(2026, 1, 10, 0, 0), "2026-01-10T00:00:00"):
        with pytest.raises(ValueError, match="timezone-aware"):
            with telemetry.span("stamp", as_of=as_of):
                pass


def test_a_naive_cut_is_refused_not_printed(monkeypatch) -> None:
    """#408 AC1: a naive ``as_of`` raises and stores no counter."""

    from janus.logging import correlation_stamp

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    naive = datetime(2026, 1, 15, 12, 0)

    with pytest.raises(ValueError) as stamp_error:
        correlation_stamp(naive)
    assert "timezone-aware" in str(stamp_error.value)

    with pytest.raises(ValueError) as metric_error:
        metrics.increment(metrics.LATENCY_MS, 1, as_of=naive)
    assert "timezone-aware" in str(metric_error.value)
    assert metrics.snapshot() == {}


def test_one_instant_lands_on_one_key(monkeypatch) -> None:
    """#408 AC2: ``+08:00`` and ``+00:00`` spellings of one instant share a key."""

    from janus.logging import correlation_stamp

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    shifted = datetime(2026, 1, 15, 8, tzinfo=timezone(timedelta(hours=8)))
    same_instant = datetime(2026, 1, 15, 0, tzinfo=timezone.utc)

    assert correlation_stamp(shifted) == correlation_stamp(same_instant)
    metrics.increment(metrics.LATENCY_MS, 1, as_of=shifted, stage="forecast")
    metrics.increment(metrics.LATENCY_MS, 1, as_of=same_instant, stage="forecast")

    keys = metrics.snapshot()
    assert len(keys) == 1
    assert "as_of=2026-01-15T00:00:00+00:00" in next(iter(keys))


def test_the_three_surfaces_spell_one_instant_alike(monkeypatch, tmp_path) -> None:
    """#408 AC3: the stamp, the metric label and the span carry the same text."""

    path = tmp_path / "spans.jsonl"
    monkeypatch.setenv("JANUS_TRACES", f"file://{path}")
    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    cut = datetime(2026, 1, 15, 8, tzinfo=timezone(timedelta(hours=8)))

    with telemetry.span("probe", as_of=cut) as record:
        metrics.increment(metrics.LATENCY_MS, 1, as_of=cut, stage="probe")
    close_traces()

    label = next(iter(metrics.snapshot()))
    as_of_text = label.split("as_of=", 1)[1].split(",", 1)[0]
    assert record["as_of"] == as_of_text == "2026-01-15T00:00:00+00:00"


def test_the_counter_key_space_is_bounded(monkeypatch) -> None:
    """#408 AC4: past the cap new label sets collapse into one overflow key."""

    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    overflow = metrics.MAX_COUNTER_KEYS + 50
    for index in range(overflow):
        metrics.increment(metrics.LATENCY_MS, 1, entity_id=f"e{index}")

    keys = metrics.snapshot()
    assert len(keys) == metrics.MAX_COUNTER_KEYS + 1
    assert keys["janus_latency_ms_total{overflow=1}"] == 50.0


def test_metrics_are_off_until_janus_metrics_opts_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#411 AC1 (`#400` AC6): the docstring must match the gate at metrics.py:45."""

    monkeypatch.delenv("JANUS_METRICS", raising=False)
    metrics.reset()
    assert metrics.metrics_enabled() is False
    with telemetry.span("ingest"):
        pass
    assert metrics.counter_map() == {}

    monkeypatch.setenv("JANUS_METRICS", "1")
    assert metrics.metrics_enabled() is True
    with telemetry.span("ingest"):
        pass
    counters = metrics.counter_map()
    # The key is the contract. The value is the measured duration in ms, not a
    # count: `metrics.observe_latency` sums milliseconds into this counter
    # (`metrics.py:125`), so pinning `1.0` here would pin a wish.
    assert list(counters) == [("janus_latency_ms_total", (("stage", "ingest"),))]
    assert 0.0 < counters[("janus_latency_ms_total", (("stage", "ingest"),))] < 60_000.0


def test_two_distinct_refusals_produce_two_warnings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#411 AC2: the latch is per cause, not per process."""

    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    telemetry.configure_traces("file:///tmp/unused-411.jsonl")
    telemetry.close_traces()

    telemetry._exporter_from("banana")
    telemetry._exporter_from("otel://host")

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2, messages
    assert "names no sink" in messages[0]
    assert "stays in-process" in messages[1]
    assert all(message.startswith("invalid JANUS_TRACES value: ") for message in messages)


def test_the_same_refusal_twice_is_still_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    telemetry.configure_traces("file:///tmp/unused-411-twice.jsonl")
    telemetry.close_traces()

    telemetry._exporter_from("banana")
    telemetry._exporter_from("banana")

    assert len(caplog.records) == 1


def test_an_exporter_failure_does_not_swallow_the_next_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#411 AC2 order B: a disabled exporter must not silence a later bad value."""

    class _ExplodingTracer(_FakeTracer):
        def start_span(self, name, context=None, attributes=None):
            if self.spans:
                raise RuntimeError("host sdk exploded")
            return super().start_span(name, context, attributes)

    _install_fake_otel(monkeypatch, _ExplodingTracer())
    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    telemetry.configure_traces("otel")
    with telemetry.span("outer"):
        with telemetry.span("inner"):
            pass
    assert telemetry.traces_enabled() is False

    telemetry._exporter_from("banana")

    messages = [record.getMessage() for record in caplog.records]
    assert any("disabled after an error: host sdk exploded" in m for m in messages)
    assert any("invalid JANUS_TRACES value: 'banana' names no sink" in m for m in messages)


def test_the_accepted_forms_are_the_documented_two(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#411 AC3: the doc sentence and the parser must name the same set."""

    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    _install_fake_otel(monkeypatch, _FakeTracer())

    assert telemetry.ACCEPTED_FORMS == ("file:///path", "otel")
    accepted = {
        manager: sink
        for manager, sink in (
            ("file:///path", telemetry._exporter_from(f"file://{tmp_path}/s.jsonl")),
            ("otel", telemetry._exporter_from("otel")),
        )
        if not isinstance(sink, telemetry._NullExporter)
    }
    assert set(accepted) == set(telemetry.ACCEPTED_FORMS)

    # Everything else is refused, including the bare collector spelling: the
    # accepted `otel` form has no host part.
    for value in ("otel://", "otel://host", "banana"):
        assert isinstance(telemetry._exporter_from(value), telemetry._NullExporter)
    assert "stays in-process" in caplog.text


def test_unaccepted_as_of_shapes_are_refused_not_returned() -> None:
    """#411 AC5: the accepted set is two shapes; everything else raises."""

    from datetime import date

    for as_of in ("not-a-date", "2026-01-10T00:00:00", date(2026, 1, 10), 42):
        with pytest.raises(ValueError, match="as_of"):
            with telemetry.span("stamp", as_of=as_of):
                pass


def test_an_unavailable_otel_extra_says_install_not_invalid(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#411 AC6: the accepted-but-missing case is not an invalid value."""

    caplog.set_level(logging.WARNING, logger="janus.telemetry")

    def _missing() -> None:
        raise telemetry._SinkUnavailable(
            "otel is accepted but this install cannot provide it: the "
            "janus-market[otel] extra is not installed"
        )

    monkeypatch.setattr(telemetry, "_OtelExporter", _missing)
    sink = telemetry._exporter_from("otel")

    assert isinstance(sink, telemetry._NullExporter)
    message = caplog.records[0].getMessage()
    assert message.startswith("JANUS_TRACES: otel is accepted but this install")
    assert "janus-market[otel]" in message
    assert "invalid" not in message


def test_relative_file_url_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#616 AC1: ``file://relative`` is not a path form and writes nothing."""

    caplog.set_level(logging.WARNING, logger="janus.telemetry")
    monkeypatch.chdir(tmp_path)

    assert telemetry.configure_traces("file://spans.jsonl") is False
    with telemetry.span("demo"):
        pass

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1, messages
    assert "accepted forms are file:///path and otel" in messages[0]
    assert not (tmp_path / "spans.jsonl").exists()


def test_empty_and_bare_paths_are_still_refused(tmp_path: Path) -> None:
    """#616 AC3: ``file://`` and a bare path stay off, and create no file."""

    assert telemetry.configure_traces("file://") is False
    assert telemetry.configure_traces("spans.jsonl") is False
    assert not (tmp_path / "spans.jsonl").exists()


def test_an_absolute_file_url_still_writes(tmp_path: Path) -> None:
    """#616 AC2: the three-slash form keeps working, unchanged."""

    target = tmp_path / "spans.jsonl"
    assert telemetry.configure_traces(f"file://{target}") is True
    with telemetry.span("demo"):
        pass
    assert target.exists()
    assert json.loads(target.read_text().splitlines()[0])["name"] == "demo"
