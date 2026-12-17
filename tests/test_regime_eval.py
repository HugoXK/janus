"""Regime model card and out-of-sample label evaluation (#737)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.analysis.regime_eval import (
    ForecastSample,
    RegimeEvaluationError,
    assign_regime_labels,
    evaluate_regime_slices,
    read_forecast_csv,
    read_price_csv,
    temporal_calibration_score,
)
from janus.analysis.regime_model import fit_regime_probabilities, model_card
from janus.cli import app
from janus.forecast.drift import SettledPoint, build_drift_report
from janus.forecast.drift_dashboard import build_dashboard_drift

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "regime" / "prices.csv"
FORECASTS = Path(__file__).resolve().parent / "fixtures" / "regime" / "forecasts.csv"


def _prices() -> pd.DataFrame:
    return read_price_csv(FIXTURE)


def _samples() -> list[ForecastSample]:
    return read_forecast_csv(FORECASTS)


def test_model_card_names_features_window_version_and_failure_modes() -> None:
    card = model_card()

    assert card["model"] == "gaussian-hmm"
    assert card["model_version"] == "regime-hmm-v1"
    assert card["features"] == ["volatility", "trend", "breadth"]
    assert card["training_window"]["default_rows"] == 252
    assert card["training_window"]["minimum_rows"] == 60
    assert card["evaluation"]["status"].startswith("research-only")
    assert "version_pinning" in card
    assert len(card["known_failure_modes"]) >= 3
    assert any("one active regime" in mode for mode in card["known_failure_modes"])

    # The copy is safe to annotate: one caller cannot mutate the contract.
    card["features"].append("future_close")
    assert "future_close" not in model_card()["features"]


def test_labels_never_move_when_a_later_row_is_appended() -> None:
    frame = _prices()
    stamps = [
        datetime(2025, 11, 30, tzinfo=timezone.utc),
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        datetime(2026, 2, 24, tzinfo=timezone.utc),
    ]
    before = assign_regime_labels(frame, stamps, max_folds=6)

    future = frame.copy()
    # Inside the last request's history on purpose: a row that lands between two
    # requested stamps is dropped for the earlier folds only by the ``<= as_of``
    # cutoff, so deleting that cutoff changes the labels asserting below. A row
    # after every stamp (the old fixture) was invisible either way.
    future.loc[pd.Timestamp("2026-02-20T12:00:00")] = {
        "close": 10_000.0,
        "breadth": 0.99,
    }
    after = assign_regime_labels(future, stamps, max_folds=6)

    early = slice(0, 2)
    assert [(label.hmm, label.rule) for label in before[early]] == [
        (label.hmm, label.rule) for label in after[early]
    ]
    # The equality above only bites if the fold really stops at its own instant.
    # Without the cutoff every fold would fit rows through 2026-02-24 and the
    # first label would silently become the last one.
    early_fold = fit_regime_probabilities(future, as_of=stamps[1])
    assert early_fold.window_end == stamps[1].strftime("%Y-%m-%dT%H:%M:%S")
    assert all(label.hmm in {"calm", "stressed"} for label in before)
    assert all(label.rule != "" for label in before)


def test_a_row_before_the_model_warmup_is_insufficient_not_forward_fitted() -> None:
    labels = assign_regime_labels(
        _prices(),
        [datetime(2025, 1, 10, tzinfo=timezone.utc)],
    )

    assert labels[0].hmm == "insufficient"
    assert labels[0].rule == "unknown"


def test_temporal_score_never_uses_the_row_itself() -> None:
    rows = [
        {
            "prediction_id": "only",
            "as_of": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "realized_at": datetime(2026, 1, 5, tzinfo=timezone.utc),
            "probability": 0.5,
            "outcome": 1,
            "hmm": "calm",
        }
    ]

    score = temporal_calibration_score(rows, "hmm", min_bin=1)

    assert score["scored"] == 0
    assert score["skipped"] == 1
    assert score["errors"] == {}


def test_evaluation_is_deterministic_and_reports_a_paired_interval() -> None:
    samples = _samples()
    first = evaluate_regime_slices(
        samples, _prices(), bootstrap=60, min_bin=2, max_folds=8
    )
    second = evaluate_regime_slices(
        samples, _prices(), bootstrap=60, min_bin=2, max_folds=8
    )

    assert first == second
    assert first["spec_version"] == "janus-regime-eval/1"
    assert first["samples"] == len(samples)
    assert first["eligible_samples"] > 0
    assert first["score"]["scored_pairs"] > 0
    low = first["score"]["ci_low"]
    high = first["score"]["ci_high"]
    delta = first["score"]["delta"]
    assert low is not None and high is not None and delta is not None
    assert low <= delta <= high
    # Sign and interval are two observations of one convention: flipping the
    # subtraction in the report has to break one of them. At these settings the
    # documented result is a small positive delta whose interval straddles zero.
    assert delta > 0
    # The verdict is a function of the interval, not a third independent value:
    # a flipped sign convention has to break one of these two branches.
    if low > 0:
        assert delta > 0 and first["score"]["verdict"] == "hmm_better"
    elif high < 0:
        assert delta < 0 and first["score"]["verdict"] == "rule_better"
    else:
        assert low <= 0 <= high
        assert first["score"]["verdict"] == "inconclusive"
    assert first["promotion"]["default_remains"] == "rule"
    assert first["model_card"]["model_version"] == first["model_version"]
    assert set(first["by_regime"]) == {"hmm", "rule"}
    assert any("exchangeable" in item for item in first["limitations"])


def test_the_forecast_fixture_is_generated_from_the_price_fixture() -> None:
    from scripts.gen_regime_forecasts import render

    assert FORECASTS.read_text(encoding="utf-8") == render()


def test_the_committed_fixture_reproduces_the_documented_negative_result() -> None:
    report = evaluate_regime_slices(_samples(), _prices())

    assert report["score"]["verdict"] == "inconclusive"
    assert report["score"]["delta"] == pytest.approx(-0.020562869166173493)
    assert report["score"]["ci_low"] == pytest.approx(-0.059456479197779556)
    assert report["score"]["ci_high"] == pytest.approx(0.021308470505198088)
    assert report["folds_fitted"] == 22
    assert report["eligible_instants"] == 22


def test_documented_out_of_sample_negative_result_matches_the_evaluation() -> None:
    analysis = Path(__file__).resolve().parent.parent / "docs" / "ANALYSIS.md"
    prices_path = "tests/fixtures/regime/prices.csv"
    forecasts_path = "tests/fixtures/regime/forecasts.csv"
    text = analysis.read_text(encoding="utf-8")
    heading = "### Out-of-sample evaluation"
    assert heading in text, f"{analysis} is missing the {heading!r} section"
    section = text.split(heading, 1)[1].split("\n### ", 1)[0]
    normalized = " ".join(section.split())

    for path in (prices_path, forecasts_path):
        assert path in section, (
            f"{analysis} does not name fixture path {path} in {heading!r}"
        )
    command = (
        "uv run janus regime evaluate \\\n"
        f"  --prices {prices_path} \\\n"
        f"  --forecasts {forecasts_path}"
    )
    assert command in section, (
        f"{analysis} does not carry the exact reproduction command in {heading!r}"
    )

    numbers = {
        "verdict": re.search(r"verdict=(inconclusive|hmm_better|rule_better)", section),
        "delta": re.search(r"delta=(-?\d+\.\d{4})", section),
        "ci": re.search(
            r"95% CI \[(-?\d+\.\d{4}), ([+-]?\d+\.\d{4})\]", section
        ),
        "folds_fitted": re.search(r"folds_fitted=(\d+)", section),
        "eligible_instants": re.search(r"eligible_instants=(\d+)", section),
    }
    for name, match in numbers.items():
        assert match is not None, (
            f"{analysis} does not document {name} in {heading!r}"
        )

    report = evaluate_regime_slices(_samples(), _prices())
    score = report["score"]
    assert numbers["verdict"].group(1) == "inconclusive", (
        f"{analysis} must document the verdict as inconclusive"
    )
    assert score["verdict"] == numbers["verdict"].group(1), (
        f"{analysis} documents verdict={numbers['verdict'].group(1)}, "
        f"but the evaluated verdict is {score['verdict']}"
    )
    assert score["delta"] is not None and score["ci_low"] is not None and score["ci_high"] is not None, (
        f"{analysis} documents a delta and CI, but the evaluated report has none"
    )
    evaluated = {
        "delta": round(float(score["delta"]), 4),
        "ci_low": round(float(score["ci_low"]), 4),
        "ci_high": round(float(score["ci_high"]), 4),
        "folds_fitted": report["folds_fitted"],
        "eligible_instants": report["eligible_instants"],
    }
    documented = {
        "delta": float(numbers["delta"].group(1)),
        "ci_low": float(numbers["ci"].group(1)),
        "ci_high": float(numbers["ci"].group(2)),
        "folds_fitted": int(numbers["folds_fitted"].group(1)),
        "eligible_instants": int(numbers["eligible_instants"].group(1)),
    }
    assert documented == evaluated, (
        f"{analysis} documents {documented}, but the evaluated report rounds to {evaluated}"
    )

    assert "`rule_based@1.0.0` stays the dashboard/default label" in normalized, (
        f"{analysis} must state that `rule_based@1.0.0` stays the dashboard/default label"
    )
    assert "research-only, not promoted" in normalized, (
        f"{analysis} must state that the HMM stays research-only, not promoted"
    )
    assert "`gaussian-hmm` / `regime-hmm-v1`" in normalized, (
        f"{analysis} must name the HMM model and version as research-only"
    )


def test_report_counts_refits_separately_from_labelled_instants() -> None:
    report = evaluate_regime_slices(
        _samples(), _prices(), bootstrap=60, min_bin=2, max_folds=8
    )

    assert report["folds_fitted"] == 4
    assert report["eligible_instants"] == 19
    assert report["folds_fitted"] < report["eligible_instants"]


def test_cli_prints_refits_and_eligible_instants_separately() -> None:
    result = CliRunner().invoke(
        app,
        [
            "regime",
            "evaluate",
            "--prices",
            str(FIXTURE),
            "--forecasts",
            str(FORECASTS),
            "--bootstrap",
            "40",
            "--min-bin",
            "2",
            "--max-folds",
            "8",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "folds_fitted=4" in result.output
    assert "eligible_instants=19" in result.output


def test_a_short_sample_is_refused_by_name() -> None:
    with pytest.raises(RegimeEvaluationError, match="at least two"):
        evaluate_regime_slices(_samples()[:1], _prices())


def test_price_reader_refuses_duplicate_dates(tmp_path: Path) -> None:
    path = tmp_path / "prices.csv"
    path.write_text("date,close\n2026-01-01,100\n2026-01-01,101\n")

    with pytest.raises(RegimeEvaluationError, match="duplicate price date"):
        read_price_csv(path)


def test_forecast_reader_refuses_a_future_outcome(tmp_path: Path) -> None:
    path = tmp_path / "forecasts.csv"
    path.write_text(
        "prediction_id,as_of,probability,outcome,realized_at\n"
        "p1,2026-01-05T00:00:00Z,0.6,1,2026-01-01T00:00:00Z\n"
    )

    with pytest.raises(RegimeEvaluationError, match="realized_at must be after"):
        read_forecast_csv(path)


def _write_forecasts(tmp_path: Path, samples: list[ForecastSample]) -> Path:
    path = tmp_path / "forecasts.csv"
    pd.DataFrame([sample.to_dict() for sample in samples]).to_csv(path, index=False)
    return path


def test_cli_card_and_evaluation_are_usable_without_a_store(tmp_path: Path) -> None:
    runner = CliRunner()
    card = runner.invoke(app, ["regime", "card", "--json"])
    assert card.exit_code == 0, card.output
    assert json.loads(card.output)["model_version"] == "regime-hmm-v1"

    forecasts = _write_forecasts(tmp_path, _samples())
    evaluated = runner.invoke(
        app,
        [
            "regime",
            "evaluate",
            "--prices",
            str(FIXTURE),
            "--forecasts",
            str(forecasts),
            "--bootstrap",
            "40",
            "--min-bin",
            "2",
            "--max-folds",
            "8",
            "--json",
        ],
    )

    assert evaluated.exit_code == 0, evaluated.output
    payload = json.loads(evaluated.output)
    assert payload["score"]["scored_pairs"] > 0
    assert payload["digest"]


def test_drift_report_names_the_regime_source_and_version() -> None:
    as_of = datetime(2026, 2, 24, tzinfo=timezone.utc)
    points = [
        SettledPoint(
            prediction_id=f"p{index}",
            outcome_id=f"o{index}",
            probability=0.5,
            outcome=float(index % 2),
            realized_at=as_of - timedelta(days=index + 1),
            source="test",
            horizon="1M",
            regime="calm" if index % 2 else "stressed",
        )
        for index in range(10)
    ]

    report = build_drift_report(
        points,
        as_of=as_of,
        window_days=5,
        baseline_days=10,
        min_samples=1,
        regime_source="gaussian-hmm",
        regime_version="regime-hmm-v1",
    ).to_dict()

    assert report["regime_source"] == "gaussian-hmm"
    assert report["regime_version"] == "regime-hmm-v1"
    assert any("gaussian-hmm" in item for item in report["limitations"])

    pinned = build_drift_report(
        points,
        as_of=as_of,
        window_days=5,
        baseline_days=10,
        min_samples=1,
        regime_source="rule_based",
    ).to_dict()
    assert (pinned["regime_source"], pinned["regime_version"]) == (
        "rule_based",
        "1.0.0",
    )

    dashboard = build_dashboard_drift(
        points,
        as_of=as_of,
        window_days=5,
        baseline_days=10,
        min_samples=1,
        regime_source="gaussian-hmm",
        regime_version="regime-hmm-v1",
    )
    assert dashboard["regime_source"] == "gaussian-hmm"
    assert dashboard["regime_version"] == "regime-hmm-v1"
    assert set(dashboard["by_regime"]) == {"calm", "stressed"}


def _seed_settled_ledger(path: Path, *, rows: int = 8) -> Path:
    """A ledger with ``rows`` settled binary forecasts, five days apart."""

    from janus.forecast.ledger import PredictionLedger
    from janus.memory.models import Outcome
    from janus.memory.store import JanusStore
    from janus.thesis.tracker import ThesisTracker

    store = JanusStore(str(path))
    base = datetime(2026, 1, 5, tzinfo=timezone.utc)
    for index in range(rows):
        as_of = base + timedelta(days=5 * index)
        thesis = ThesisTracker(store).create(
            entity_id="ACME", statement="drift seed", horizon="1M", as_of=as_of
        )
        prediction = PredictionLedger(store).record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=as_of,
            model_version="logit-v1",
            features_hash="features",
            probability=0.5,
        )
        outcome = Outcome(
            id=f"out-{index}",
            prediction_id=prediction.id,
            realized_value={"score": float(index % 2)},
            realized_at=as_of + timedelta(days=1),
            source="test",
            score=float(index % 2),
        )
        store.insert_outcome(outcome)
        store.attach_outcome(prediction.id, outcome.id)
    store.close()
    return path


def test_price_reader_refuses_an_empty_file_by_name(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    path.write_bytes(b"")

    with pytest.raises(RegimeEvaluationError, match="cannot read prices"):
        read_price_csv(path)


def test_forecast_reader_refuses_an_empty_file_by_name(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    path.write_bytes(b"")

    with pytest.raises(RegimeEvaluationError, match="cannot read forecasts"):
        read_forecast_csv(path)


def test_cli_refuses_an_empty_prices_file_like_any_other_bad_input(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    missing_columns = tmp_path / "missing.csv"
    missing_columns.write_text("date\n2026-01-01\n")
    forecasts = _write_forecasts(tmp_path, _samples())
    common = [
        "regime",
        "evaluate",
        "--forecasts",
        str(forecasts),
        "--bootstrap",
        "20",
        "--min-bin",
        "2",
    ]

    bad_columns = runner.invoke(app, [*common, "--prices", str(missing_columns)])
    zero_bytes = runner.invoke(app, [*common, "--prices", str(empty)])

    # Equality, not a hardcoded 2: the empty file is just another refused input.
    assert zero_bytes.exit_code == bad_columns.exit_code
    assert zero_bytes.exit_code != 0
    for result in (bad_columns, zero_bytes):
        assert "Traceback" not in result.output
        assert "pandas.errors." not in result.output
    assert str(empty) in zero_bytes.output


def test_module_entry_point_reaches_every_command_group() -> None:
    import subprocess
    import sys

    root = Path(__file__).resolve().parent.parent
    for argv, commands in (
        (["regime", "--help"], ("card", "evaluate", "drift")),
        (["asof", "--help"], ()),
    ):
        result = subprocess.run(
            [sys.executable, "-m", "janus.cli", *argv],
            capture_output=True,
            text=True,
            cwd=root,
            check=False,
        )
        output = result.stdout + result.stderr
        assert result.returncode == 0, output
        assert "No such command" not in output
        for command in commands:
            assert command in result.stdout


def test_store_forecasts_reads_back_settled_rows(tmp_path: Path) -> None:
    from janus.analysis.regime_eval import store_forecasts
    from janus.memory.store import JanusStore

    path = _seed_settled_ledger(tmp_path / "ledger.db")
    store = JanusStore(str(path))
    try:
        samples = store_forecasts(store)
        cut = store_forecasts(store, as_of=datetime(2026, 1, 21, tzinfo=timezone.utc))
    finally:
        store.close()

    assert len(samples) == 8
    assert {sample.outcome for sample in samples} == {0, 1}
    assert all(sample.probability == pytest.approx(0.5) for sample in samples)
    assert samples[0].realized_at > samples[0].as_of
    # The cutoff is on both stamps, so the later rows drop out by name.
    assert 0 < len(cut) < len(samples)
    assert all(sample.realized_at <= datetime(2026, 1, 21, tzinfo=timezone.utc) for sample in cut)


def test_drift_cli_names_the_hmm_source_and_counts_slices(tmp_path: Path) -> None:
    path = _seed_settled_ledger(tmp_path / "ledger.db")

    result = CliRunner().invoke(
        app,
        [
            "regime",
            "drift",
            "--prices",
            str(FIXTURE),
            "--db",
            str(path),
            "--min-samples",
            "2",
            "--window-days",
            "10",
            "--baseline-days",
            "20",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["regime_source"] == "gaussian-hmm"
    assert payload["regime_version"] == "regime-hmm-v1"
    assert payload["slices"]
    assert sum(item["n_recent"] for item in payload["slices"]) > 0


def test_two_points_never_collapse_on_a_shared_outcome_id() -> None:
    """The drift report reads ``outcome_id`` but never groups or de-duplicates it.

    The regime CLI fills it with the prediction id (the ledger's settled pair is
    one-to-one there); this pins that a shared value cannot silently merge rows.
    """

    as_of = datetime(2026, 2, 24, tzinfo=timezone.utc)
    points = [
        SettledPoint(
            prediction_id=f"p{index}",
            outcome_id="shared",
            probability=0.5,
            outcome=float(index % 2),
            realized_at=as_of - timedelta(days=index + 1),
            source="test",
            regime="calm",
        )
        for index in range(4)
    ]
    points += [
        SettledPoint(
            prediction_id=f"b{index}",
            outcome_id="shared",
            probability=0.5,
            outcome=float(index % 2),
            realized_at=as_of - timedelta(days=20 + index),
            source="test",
            regime="calm",
        )
        for index in range(4)
    ]

    report = build_drift_report(
        points,
        as_of=as_of,
        window_days=5,
        baseline_days=20,
        min_samples=1,
        regime_source="gaussian-hmm",
        regime_version="regime-hmm-v1",
    ).to_dict()

    regime_slices = [item for item in report["slices"] if item["kind"] == "regime"]
    assert [item["n_recent"] for item in regime_slices] == [4]
    assert [item["n_baseline"] for item in regime_slices] == [4]
