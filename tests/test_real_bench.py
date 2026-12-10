from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.beliefbench import BeliefBenchPackError, load_pack
from janus.eval.real_pack import (
    PackBuildError,
    build_walk_forward_pack,
    coverage,
    write_pack,
)

runner = CliRunner()


def _panel(symbols: int = 2, sessions: int = 90) -> pd.DataFrame:
    index = pd.date_range("2024-01-01", periods=sessions, freq="B", tz="UTC")
    steps = np.arange(sessions, dtype=float)
    return pd.DataFrame(
        {
            f"SYM{number}": 100.0
            + number * 10.0
            + 0.08 * steps
            + number * np.sin(steps / (5.0 + number))
            for number in range(symbols)
        },
        index=index,
    )


def _write_csv(path: Path, panel: pd.DataFrame) -> None:
    rows = [
        {"date": stamp.date().isoformat(), "symbol": symbol, "close": float(value)}
        for stamp, row in panel.iterrows()
        for symbol, value in row.items()
    ]
    pd.DataFrame(rows).to_csv(path, index=False)


def test_each_question_is_fixed_before_the_resolution() -> None:
    panel = _panel(symbols=1)

    built = build_walk_forward_pack(
        panel, pack_id="real-test-v1", horizons=("1W",), fold_every=20
    )

    assert built.payload["scenarios"]
    for scenario in built.payload["scenarios"]:
        as_of = datetime.fromisoformat(scenario["as_of"])
        resolved = datetime.fromisoformat(scenario["resolved_at"])
        assert resolved > as_of
        assert scenario["evidence"][0]["observed_at"] == scenario["as_of"]
        assert ">" not in str(as_of)  # sanity: the value is a real timestamp
        assert scenario["resolution"]["outcome"] in (0, 1)
        assert scenario["resolution"]["answer"] in ("up", "down")
        assert scenario["question"].startswith("Will SYM0 close above ")


def test_the_outcome_is_the_later_close_against_the_as_of_close() -> None:
    panel = _panel(symbols=1)
    built = build_walk_forward_pack(
        panel, pack_id="real-test-v1", horizons=("1D",), fold_every=15
    )
    scenario = built.payload["scenarios"][0]
    as_of = datetime.fromisoformat(scenario["as_of"])
    resolved = datetime.fromisoformat(scenario["resolved_at"])
    base = float(panel.loc[pd.Timestamp(as_of), "SYM0"])
    later = float(panel.loc[pd.Timestamp(resolved), "SYM0"])

    assert scenario["resolution"]["threshold"] == base
    assert scenario["resolution"]["resolved_close"] == later
    assert scenario["resolution"]["outcome"] == (1 if later > base else 0)


def test_the_same_panel_produces_the_same_pack_and_panel_hash() -> None:
    panel = _panel(symbols=3)

    first = build_walk_forward_pack(panel, pack_id="real-v1", horizons=("1M",))
    second = build_walk_forward_pack(panel, pack_id="real-v1", horizons=("1M",))

    assert first.to_dict() == second.to_dict()
    assert first.payload["provenance"]["panel_sha256"] == second.payload["provenance"]["panel_sha256"]
    assert first.payload["provenance"]["authored"] == "operator-supplied"


def test_a_short_panel_is_refused_by_name() -> None:
    with pytest.raises(PackBuildError, match="needs more than"):
        build_walk_forward_pack(
            _panel(symbols=1, sessions=60),
            pack_id="real-v1",
            horizons=("1Y",),
        )


def test_the_pack_is_not_readable_without_the_external_flag(tmp_path: Path) -> None:
    built = build_walk_forward_pack(
        _panel(symbols=1), pack_id="real-v1", horizons=("1W",)
    )
    path = write_pack(tmp_path / "pack.json", built)

    with pytest.raises(BeliefBenchPackError, match="allow_external"):
        load_pack(path)
    bench = load_pack(path, enforce_coverage=False, allow_external=True)
    assert bench.pack_id == "real-v1"
    assert len(bench) == len(built)


def test_coverage_reports_counts_and_missing_regimes() -> None:
    built = build_walk_forward_pack(
        _panel(symbols=2), pack_id="real-v1", horizons=("1D", "1W")
    )

    summary = coverage(built)

    assert summary["scenarios"] == len(built)
    assert set(summary["horizons"]) == {"1D", "1W"}
    assert summary["tags"] == {"equity": len(built)}
    assert "missing_regimes" in summary


def test_cli_builds_a_small_pack_for_inspection(tmp_path: Path) -> None:
    panel = _panel(symbols=1)
    prices = tmp_path / "prices.csv"
    _write_csv(prices, panel)
    out = tmp_path / "pack.json"

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench-build",
            "--prices",
            str(prices),
            "--out",
            str(out),
            "--pack-id",
            "real-cli-v1",
            "--horizon",
            "1W",
            "--allow-small",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["scenarios"] > 0
    assert payload["publishable"] is False
    assert out.exists()
    assert json.loads(out.read_text())["provenance"]["authored"] == "operator-supplied"


def test_cli_refuses_a_pack_that_misses_coverage(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_csv(prices, _panel(symbols=1))

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench-build",
            "--prices",
            str(prices),
            "--out",
            str(tmp_path / "pack.json"),
            "--pack-id",
            "real-cli-v1",
            "--horizon",
            "1W",
        ],
    )

    assert result.exit_code == 1
    assert "needs at least" in result.output


def _falling_tail_panel(symbols: int = 2, sessions: int = 120, crash_at: int = 100) -> pd.DataFrame:
    """A rising panel that falls after ``crash_at``.

    A scenario minted before the cut must be byte-identical whether the later
    rows exist or not; a regime read from the whole series would notice them.
    """

    index = pd.date_range("2024-01-01", periods=sessions, freq="B", tz="UTC")
    steps = np.arange(sessions, dtype=float)
    level = 100.0 + 0.12 * np.minimum(steps, crash_at - 1.0)
    fall = np.where(steps >= crash_at, (steps - crash_at + 1.0) * 1.8, 0.0)
    base = level - fall
    return pd.DataFrame(
        {f"SYM{number}": base + number * 10.0 for number in range(symbols)},
        index=index,
    )


def test_a_past_scenario_is_identical_when_later_rows_are_added() -> None:
    cut = 100
    panel = _falling_tail_panel(sessions=120)
    full = build_walk_forward_pack(
        panel, pack_id="cut-v1", horizons=("1W", "1M"), fold_every=10
    )
    shorter = build_walk_forward_pack(
        panel.iloc[:cut], pack_id="cut-v1", horizons=("1W", "1M"), fold_every=10
    )

    full_by_id = {scenario["id"]: scenario for scenario in full.payload["scenarios"]}
    overlap = 0
    for scenario in shorter.payload["scenarios"]:
        assert datetime.fromisoformat(scenario["resolved_at"]).date() < panel.index[cut].date()
        assert scenario["id"] in full_by_id
        assert scenario == full_by_id[scenario["id"]]
        overlap += 1
    assert overlap > 0


def test_a_truncated_panel_cannot_resolve_a_question_after_its_last_row() -> None:
    cut = 100
    panel = _falling_tail_panel(sessions=120)

    shorter = build_walk_forward_pack(
        panel.iloc[:cut], pack_id="cut-v2", horizons=("1W",), fold_every=10
    )

    last = panel.index[cut - 1].to_pydatetime()
    for scenario in shorter.payload["scenarios"]:
        assert datetime.fromisoformat(scenario["resolved_at"]) <= last


def test_row_order_does_not_change_the_pack() -> None:
    panel = _falling_tail_panel(sessions=120)
    shuffled = panel.sample(frac=1.0, random_state=7)

    first = build_walk_forward_pack(
        panel, pack_id="order-v1", horizons=("1W",), fold_every=10
    )
    second = build_walk_forward_pack(
        shuffled, pack_id="order-v1", horizons=("1W",), fold_every=10
    )

    assert json.dumps(first.to_dict(), sort_keys=True) == json.dumps(
        second.to_dict(), sort_keys=True
    )


def test_cli_refuses_a_duplicated_row_before_writing_a_pack(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_csv(prices, _panel(symbols=1, sessions=90))
    frame = pd.read_csv(prices)
    pd.concat([frame, frame.iloc[[0]]], ignore_index=True).to_csv(prices, index=False)
    out = tmp_path / "pack.json"

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench-build",
            "--prices",
            str(prices),
            "--out",
            str(out),
            "--pack-id",
            "dup-v1",
            "--allow-small",
        ],
    )

    assert result.exit_code != 0
    assert "duplicate (date, symbol) row" in result.output
    assert not out.exists()
