"""Trace-level evaluation: citations, lookahead, budget and judge calibration."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.trace import (
    Confusion,
    TraceError,
    evaluate_trace,
    load_trace,
    parse_step,
    trace_payload,
)

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _raw(step: int, **overrides):
    value = {
        "step": step,
        "tool": "janus_as_of_query",
        "as_of": "2026-06-01T00:00:00+00:00",
        "arguments": {"entity": "ACME"},
        "claim": f"claim {step}",
        "citations": [
            {
                "observation_id": f"obs-{step}",
                "start": 0,
                "end": 5,
                "published_at": "2026-05-01T00:00:00+00:00",
            }
        ],
    }
    value.update(overrides)
    return value


def _steps(*overrides):
    return tuple(
        parse_step(_raw(index, **(overrides[index - 1] if overrides else {})), previous=index - 1)
        for index in range(1, len(overrides) + 1)
    )


def test_a_trace_scores_citations_and_budget() -> None:
    report = evaluate_trace(
        _steps(
            {},
            {"citations": []},
            {"citations": [], "claim": None},
        ),
        max_steps=2,
    )
    assert report.steps == 3
    assert report.claims == 2
    assert report.cited_claims == 1
    assert report.uncited_claims == 1
    assert report.citation_coverage == pytest.approx(0.5)
    assert report.budget_ok is False
    assert report.tools == ("janus_as_of_query",)


def test_a_citation_published_after_the_step_is_a_lookahead() -> None:
    steps = _steps(
        {
            "citations": [
                {
                    "observation_id": "future",
                    "start": 0,
                    "end": 5,
                    "published_at": "2026-07-01T00:00:00+00:00",
                }
            ]
        }
    )
    report = evaluate_trace(steps)
    assert report.lookahead_claims == 1


def test_a_write_tool_and_a_repeated_call_are_reported() -> None:
    report = evaluate_trace(
        _steps(
            {"tool": "janus_thesis_create"},
            {"tool": "janus_thesis_create"},
        )
    )
    assert report.write_steps == 2
    assert report.repeated_calls == 1


def test_perfect_judge_agreement_has_kappa_one() -> None:
    report = evaluate_trace(
        _steps(
            {"judge_supported": True, "gold_supported": True},
            {"judge_supported": True, "gold_supported": True},
            {"judge_supported": False, "gold_supported": False},
            {"judge_supported": False, "gold_supported": False},
        )
    )
    assert report.confusion.agreement == pytest.approx(1.0)
    assert report.confusion.kappa == pytest.approx(1.0)


def test_a_judge_that_always_says_supported_has_zero_kappa_on_balanced_labels() -> None:
    report = evaluate_trace(
        _steps(
            {"judge_supported": True, "gold_supported": True},
            {"judge_supported": True, "gold_supported": False},
        )
    )
    assert report.confusion.agreement == pytest.approx(0.5)
    assert report.confusion.kappa == pytest.approx(0.0)


def test_no_judge_pairs_leaves_calibration_null() -> None:
    report = evaluate_trace(_steps({}))
    assert report.confusion.n == 0
    assert report.confusion.agreement is None
    assert report.confusion.kappa is None


def test_steps_must_strictly_increase() -> None:
    with pytest.raises(TraceError) as excinfo:
        parse_step(_raw(1), previous=1)
    assert "strictly increase" in str(excinfo.value)


def test_a_naive_as_of_is_refused() -> None:
    with pytest.raises(TraceError):
        parse_step(_raw(1, as_of="2026-06-01T00:00:00"), previous=0)


def test_a_citation_span_must_be_ordered() -> None:
    with pytest.raises(TraceError):
        parse_step(
            _raw(1, citations=[{"observation_id": "x", "start": 5, "end": 5}]),
            previous=0,
        )


def test_a_citation_needs_an_observation_id() -> None:
    with pytest.raises(TraceError):
        parse_step(
            _raw(1, citations=[{"observation_id": "", "start": 0, "end": 5}]),
            previous=0,
        )


def test_load_trace_reads_jsonl_and_skips_blank_lines(tmp_path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(line)
            for line in (
                _raw(1),
                _raw(2, claim=None),
            )
        )
        + "\n\n",
        encoding="utf-8",
    )
    steps = load_trace(path)
    assert len(steps) == 2
    assert steps[1].claim is None


def test_load_trace_names_a_bad_line(tmp_path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text('{"step": 1, "tool": ""}\n', encoding="utf-8")
    with pytest.raises(TraceError) as excinfo:
        load_trace(path)
    assert ":1:" in str(excinfo.value)


def test_the_digest_is_stable_and_content_addressed() -> None:
    first = evaluate_trace(_steps({}))
    second = evaluate_trace(_steps({}))
    assert first.trace_hash == second.trace_hash
    assert first.trace_hash == trace_payload(first)["trace_hash"]
    changed = evaluate_trace(_steps({"tool": "janus_source_spans"}))
    assert changed.trace_hash != first.trace_hash


def test_confusion_kappa_is_null_when_one_class_only() -> None:
    confusion = Confusion(true_positive=2, true_negative=0, false_positive=0, false_negative=0)
    assert confusion.agreement == pytest.approx(1.0)
    assert confusion.kappa is None


def test_the_cli_emits_json_and_fails_on_a_leak(tmp_path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text(
        json.dumps(
            _raw(
                1,
                citations=[
                    {
                        "observation_id": "future",
                        "start": 0,
                        "end": 5,
                        "published_at": "2026-07-01T00:00:00+00:00",
                    }
                ],
                judge_supported=True,
                gold_supported=False,
            )
        )
        + "\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["eval", "trace", "--trace", str(path), "--max-steps", "1", "--json"]
    )
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["lookahead_claims"] == 1
    assert payload["trace_hash"] == trace_payload(evaluate_trace(load_trace(path), max_steps=1))["trace_hash"]
    assert payload["judge"]["false_positive"] == 1


def test_the_cli_reports_a_clean_trace(tmp_path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text(json.dumps(_raw(1)) + "\n", encoding="utf-8")
    result = runner.invoke(app, ["eval", "trace", "--trace", str(path)])
    assert result.exit_code == 0, result.output + result.stderr
    assert "steps=1" in result.output
    assert "trace_hash" in result.output


def test_a_claim_less_step_still_reports_a_lookahead() -> None:
    report = evaluate_trace(
        _steps(
            {
                "claim": None,
                "citations": [
                    {
                        "observation_id": "future",
                        "start": 0,
                        "end": 5,
                        "published_at": "2026-07-01T00:00:00+00:00",
                    }
                ],
            }
        )
    )
    assert report.claims == 0
    assert report.lookahead_claims == 1


def test_the_cli_fails_a_claim_less_leak(tmp_path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text(
        json.dumps(
            _raw(
                1,
                claim=None,
                citations=[
                    {
                        "observation_id": "future",
                        "start": 0,
                        "end": 5,
                        "published_at": "2026-07-01T00:00:00+00:00",
                    }
                ],
            )
        )
        + "\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["eval", "trace", "--trace", str(path), "--max-steps", "1", "--json"]
    )
    assert result.exit_code == 1, result.output + result.stderr
    assert json.loads(result.output)["lookahead_claims"] == 1


def test_a_non_utf8_trace_is_a_named_error(tmp_path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_bytes(b'{"step": 1}\n\xff')
    with pytest.raises(TraceError) as excinfo:
        load_trace(path)
    assert "UTF-8" in str(excinfo.value)
    result = runner.invoke(app, ["eval", "trace", "--trace", str(path)])
    assert result.exit_code == 2
    assert "trace:" in result.output


@pytest.mark.parametrize("bad", [{}, "", 0, False])
def test_citations_must_be_a_list(bad) -> None:
    with pytest.raises(TraceError) as excinfo:
        parse_step(_raw(1, citations=bad), previous=0)
    assert "citations must be a list" in str(excinfo.value)


def test_the_digest_covers_step_content_not_only_aggregates() -> None:
    first = evaluate_trace(_steps({"claim": "trace A"}))
    second = evaluate_trace(_steps({"claim": "trace B"}))
    assert first.claims == second.claims == 1
    assert first.trace_hash != second.trace_hash
    wider = evaluate_trace(
        _steps(
            {
                "citations": [
                    {
                        "observation_id": "obs-1",
                        "start": 0,
                        "end": 9,
                        "published_at": "2026-05-01T00:00:00+00:00",
                    }
                ]
            }
        )
    )
    assert wider.trace_hash != first.trace_hash
