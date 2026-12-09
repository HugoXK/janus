"""Regime model card and out-of-sample label evaluation (#737)."""

from __future__ import annotations

import json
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
from janus.analysis.regime_model import model_card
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
    future.loc[pd.Timestamp("2026-03-02")] = {
        "close": 10_000.0,
        "breadth": 0.99,
    }
    after = assign_regime_labels(future, stamps, max_folds=6)

    assert [(label.hmm, label.rule) for label in before] == [
        (label.hmm, label.rule) for label in after
    ]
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
    assert first["score"]["verdict"] in {
        "hmm_better",
        "rule_better",
        "inconclusive",
    }
    low = first["score"]["ci_low"]
    high = first["score"]["ci_high"]
    assert low is not None and high is not None
    assert low <= high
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
