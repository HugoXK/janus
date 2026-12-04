from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.analysis.factors import (
    FactorDataError,
    FactorInputError,
    factor_exposures,
    factors_hash,
    load_panel_csv,
)
from janus.cli import app

runner = CliRunner()
FIXTURES = Path(__file__).parent / "fixtures" / "factors"
AS_OF = "2026-04-10T00:00:00Z"
STAMP = datetime(2026, 4, 10, tzinfo=timezone.utc)


def _run(*args: str):
    return runner.invoke(app, ["factors", "exposure", *args])


def test_exposures_fixture() -> None:
    prices, volumes = load_panel_csv(FIXTURES / "prices_4.csv")
    panel = factor_exposures(prices, volumes, as_of=STAMP)

    assert panel.winsorized is False
    assert panel.session_counts == {"AAA": 70, "BBB": 70, "CCC": 70, "DDD": 70}

    momentum = {
        "AAA": (0.124506, 0.4192),
        "BBB": (0.246094, 1.2411),
        "CCC": (-0.159898, -1.5031),
        "DDD": (0.039228, -0.1572),
    }
    for symbol, (raw, z) in momentum.items():
        value = panel.rows[symbol]["momentum_63"]
        assert value.raw == pytest.approx(raw, abs=5e-7)
        assert value.z == pytest.approx(z, abs=5e-5)

    low_vol = {
        "AAA": (-0.001012, 0.5501),
        "BBB": (-0.003564, -1.4149),
        "CCC": (-0.002221, -0.3805),
        "DDD": (-0.000109, 1.2453),
    }
    for symbol, (raw, z) in low_vol.items():
        value = panel.rows[symbol]["low_vol_63"]
        assert value.raw == pytest.approx(raw, abs=5e-7)
        assert value.z == pytest.approx(z, abs=5e-5)

    liquidity = {
        "AAA": (111.8, -0.6157),
        "BBB": (247.2, 0.9588),
        "CCC": (51.15, -1.3210),
        "DDD": (248.85, 0.9780),
    }
    for symbol, (raw, z) in liquidity.items():
        value = panel.rows[symbol]["liquidity_21"]
        assert value.raw == pytest.approx(raw, abs=5e-3)
        assert value.z == pytest.approx(z, abs=5e-5)


def test_exposures_cli_prints_expected_numbers() -> None:
    result = _run("--input", str(FIXTURES / "prices_4.csv"), "--as-of", AS_OF)
    assert result.exit_code == 0, result.output
    for token in (
        "momentum_63 raw=0.124506",
        "z=0.4192",
        "z=1.2411",
        "z=-1.5031",
        "z=-0.1572",
        "low_vol_63 raw=-0.001012",
        "liquidity_21 raw=111.800000",
        "winsorized=false",
        "factor_versions liquidity_21=v1 low_vol_63=v1 momentum_63=v1",
    ):
        assert token in result.output


def test_winsorize_clip() -> None:
    prices, volumes = load_panel_csv(FIXTURES / "prices_5.csv")
    panel = factor_exposures(prices, volumes, as_of=STAMP)

    assert panel.winsorized is True
    expected = {
        "AAA": (-0.3328, 0.124506),
        "BBB": (-0.0046, 0.246094),
        "CCC": (-0.9931, -0.120073),
        "DDD": (-0.5631, 0.039228),
        "EEE": (1.8936, 0.949219),
    }
    for symbol, (z, clipped) in expected.items():
        value = panel.rows[symbol]["momentum_63"]
        assert value.z == pytest.approx(z, abs=5e-5)
        assert value.winsorized == pytest.approx(clipped, abs=5e-7)

    result = _run("--input", str(FIXTURES / "prices_5.csv"), "--as-of", AS_OF)
    assert result.exit_code == 0, result.output
    assert "winsorized=true" in result.output
    assert "z=1.8936" in result.output


def _write_subset(tmp_path: Path, sessions: int, name: str = "prices.csv") -> Path:
    frame = pd.read_csv(FIXTURES / "prices_4.csv")
    frame["date"] = pd.to_datetime(frame["date"])
    dates = sorted(frame["date"].unique())[:sessions]
    path = tmp_path / name
    frame[frame["date"].isin(dates)].to_csv(path, index=False)
    return path


def test_insufficient_history_fails_whole_cross_section(tmp_path: Path) -> None:
    path = _write_subset(tmp_path, 41)
    result = _run("--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 3, result.output
    assert "insufficient data — AAA has 41 sessions, needs 64" in result.output


def test_as_of_selects_history_not_last_row(tmp_path: Path) -> None:
    result = _run(
        "--input",
        str(FIXTURES / "prices_4.csv"),
        "--as-of",
        "2026-03-06T00:00:00Z",
    )
    assert result.exit_code == 3, result.output
    assert "insufficient data — AAA has 45 sessions, needs 64" in result.output


def test_non_positive_close_is_invalid(tmp_path: Path) -> None:
    frame = pd.read_csv(FIXTURES / "prices_4.csv")
    frame["date"] = pd.to_datetime(frame["date"])
    mask = (frame["symbol"] == "CCC") & (frame["date"] == pd.Timestamp("2026-02-03"))
    frame.loc[mask, "close"] = 0.0
    path = tmp_path / "bad_close.csv"
    frame.to_csv(path, index=False)

    result = _run("--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 2, result.output
    assert "invalid input — CCC close 0.0 on 2026-02-03" in result.output


def test_zero_volume_window_is_invalid(tmp_path: Path) -> None:
    frame = pd.read_csv(FIXTURES / "prices_4.csv")
    frame["date"] = pd.to_datetime(frame["date"])
    mask = frame["symbol"] == "DDD"
    dates = sorted(frame.loc[mask, "date"].unique())[-21:]
    frame.loc[mask & frame["date"].isin(dates), "volume"] = 0.0
    path = tmp_path / "zero_volume.csv"
    frame.to_csv(path, index=False)

    result = _run("--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 2, result.output
    assert "volume is zero for every session in the last 21 sessions" in result.output


def test_degenerate_cross_section(tmp_path: Path) -> None:
    dates = pd.bdate_range("2026-01-05", periods=65)
    rows = []
    for symbol in ("AAA", "BBB", "CCC", "DDD", "EEE"):
        for index, day in enumerate(dates):
            rows.append(
                {
                    "date": day,
                    "symbol": symbol,
                    "close": 100.0 + index,
                    "volume": 1_000_000.0,
                }
            )
    path = tmp_path / "degenerate.csv"
    pd.DataFrame(rows).to_csv(path, index=False)

    result = _run("--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 3, result.output
    assert (
        "degenerate cross-section — momentum_63 has zero variance across 5 names" in result.output
    )


def test_as_of_must_be_timezone_aware() -> None:
    result = _run("--input", str(FIXTURES / "prices_4.csv"), "--as-of", "2026-04-10T00:00:00")
    assert result.exit_code == 2, result.output
    assert "must include a timezone offset" in result.output


def test_determinism_and_reproducible_hash(tmp_path: Path) -> None:
    first = _run("--input", str(FIXTURES / "prices_4.csv"), "--as-of", AS_OF)
    second = _run("--input", str(FIXTURES / "prices_4.csv"), "--as-of", AS_OF)
    assert first.exit_code == second.exit_code == 0
    assert first.output == second.output

    prices, volumes = load_panel_csv(FIXTURES / "prices_4.csv")
    panel = factor_exposures(prices, volumes, as_of=STAMP)
    again = factor_exposures(prices, volumes, as_of=STAMP)
    assert factors_hash(panel) == factors_hash(again)

    changed = prices.copy()
    changed.iloc[-1, changed.columns.get_loc("AAA")] *= 1.0001
    changed_panel = factor_exposures(changed, volumes, as_of=STAMP)
    assert factors_hash(changed_panel) != factors_hash(panel)


def test_input_order_does_not_change_the_panel(tmp_path: Path) -> None:
    frame = pd.read_csv(FIXTURES / "prices_4.csv")
    shuffled = frame.sample(frac=1.0, random_state=42)
    path = tmp_path / "shuffled.csv"
    shuffled.to_csv(path, index=False)

    prices, volumes = load_panel_csv(FIXTURES / "prices_4.csv")
    other_prices, other_volumes = load_panel_csv(path)
    panel = factor_exposures(prices, volumes, as_of=STAMP)
    other = factor_exposures(other_prices, other_volumes, as_of=STAMP)
    assert factors_hash(panel) == factors_hash(other)


def test_cli_footer_carries_provenance() -> None:
    result = _run("--input", str(FIXTURES / "prices_4.csv"), "--as-of", AS_OF)
    assert result.exit_code == 0, result.output
    assert "factors_hash " in result.output
    assert f"input {FIXTURES / 'prices_4.csv'}" in result.output
    assert "as_of 2026-04-10T00:00:00+00:00" in result.output
    assert "sessions AAA=70 BBB=70 CCC=70 DDD=70" in result.output
    assert "factor_versions liquidity_21=v1" in result.output


def test_duplicate_rows_and_missing_columns_are_invalid(tmp_path: Path) -> None:
    frame = pd.read_csv(FIXTURES / "prices_4.csv")
    path = tmp_path / "duplicate.csv"
    pd.concat([frame, frame.iloc[[0]]]).to_csv(path, index=False)
    with pytest.raises(FactorInputError, match="duplicate"):
        load_panel_csv(path)

    missing = tmp_path / "missing.csv"
    frame.drop(columns=["volume"]).to_csv(missing, index=False)
    with pytest.raises(FactorInputError, match="missing column"):
        load_panel_csv(missing)


def test_factor_data_error_is_not_input_error() -> None:
    prices, volumes = load_panel_csv(FIXTURES / "prices_4.csv")
    short = prices.iloc[:10]
    with pytest.raises(FactorDataError):
        factor_exposures(short, volumes.iloc[:10], as_of=STAMP)


def test_json_output_is_sorted_and_complete() -> None:
    result = _run("--input", str(FIXTURES / "prices_4.csv"), "--as-of", AS_OF, "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)

    assert payload["as_of"] == "2026-04-10T00:00:00+00:00"
    assert payload["winsorized"] is False
    assert [row["symbol"] for row in payload["rows"]] == ["AAA", "BBB", "CCC", "DDD"]
    assert payload["factor_versions"] == {
        "liquidity_21": "v1",
        "low_vol_63": "v1",
        "momentum_63": "v1",
    }
    assert len(payload["factors_hash"]) == 64
    assert payload["sessions"] == {"AAA": 70, "BBB": 70, "CCC": 70, "DDD": 70}


def test_unreadable_panel_is_a_named_input_error(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("")

    result = _run("--input", str(empty), "--as-of", AS_OF)
    assert result.exit_code == 2, result.output
    assert "cannot read" in result.output

    result = _run("--input", str(tmp_path / "absent.csv"), "--as-of", AS_OF)
    assert result.exit_code == 2, result.output
    assert "cannot read" in result.output
