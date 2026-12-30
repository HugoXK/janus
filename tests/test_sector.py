from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from janus.analysis.sector import (
    SectorFundamentalsError,
    SectorSmoothingError,
    classify_quadrant,
    relative_returns,
    rrg_coordinates,
    sector_breadth,
    sector_snapshot,
)


def _sector_prices() -> tuple[pd.DataFrame, pd.Series]:
    index = pd.date_range("2025-01-01", periods=220, freq="D")
    bench = pd.Series(100.0 * (1.005 ** np.arange(220)), index=index)
    first = np.where(np.arange(220) < 160, 0.005, 0.015)
    second = np.where(np.arange(220) < 160, 0.005, -0.005)
    accelerating = pd.Series(100.0 * np.cumprod(1 + first), index=index)
    decelerating = pd.Series(100.0 * np.cumprod(1 + second), index=index)
    prices = pd.DataFrame(
        {"Accelerating": accelerating, "Decelerating": decelerating, "Benchmark": bench}
    )
    return prices, bench


def test_relative_returns_columns_and_direction() -> None:
    prices, bench = _sector_prices()
    returns = relative_returns(prices, bench, window=63)

    assert list(returns.columns) == ["Accelerating", "Decelerating", "Benchmark"]
    assert returns.iloc[-1]["Accelerating"] > 0
    assert returns.iloc[-1]["Decelerating"] < 0


def test_classify_quadrant() -> None:
    assert classify_quadrant(101, 101) == "leading"
    assert classify_quadrant(99, 101) == "weakening"
    assert classify_quadrant(99, 99) == "lagging"
    assert classify_quadrant(101, 99) == "improving"
    assert classify_quadrant(float("nan"), 99) == "neutral"


def test_rrg_and_snapshot() -> None:
    prices, bench = _sector_prices()
    rrg = rrg_coordinates(prices, bench)
    snapshot = sector_snapshot(prices, bench)
    breadth = sector_breadth(prices, window=50)

    assert set(rrg.columns) == {"rs_ratio", "rs_momentum", "quadrant"}
    assert rrg.loc["Accelerating", "rs_ratio"] > rrg.loc["Decelerating", "rs_ratio"]
    assert snapshot.shape[0] == 3
    assert snapshot["breadth"].between(0.0, 1.0).all()
    assert breadth.between(0.0, 1.0).all()


def _as_of(year: int, month: int, day: int = 1) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


def _fundamentals() -> pd.DataFrame:
    """Two sectors; only one of them has a vintage visible before September."""

    return pd.DataFrame(
        [
            {
                "sector": "Accelerating",
                "pe_ratio": 18.0,
                "revenue_growth_yoy": 0.08,
                "published_at": _as_of(2025, 5, 15),
            },
            {
                "sector": "Accelerating",
                "pe_ratio": 24.0,
                "revenue_growth_yoy": 0.12,
                "published_at": _as_of(2025, 9, 15),
            },
            {
                "sector": "Decelerating",
                "pe_ratio": 12.0,
                "revenue_growth_yoy": -0.03,
                "published_at": _as_of(2025, 9, 20),
            },
        ]
    )


def test_snapshot_includes_fundamentals_point_in_time() -> None:
    prices, bench = _sector_prices()
    early = sector_snapshot(
        prices, bench, fundamentals=_fundamentals(), as_of=_as_of(2025, 8)
    )

    assert {"pe_ratio", "revenue_growth_yoy"} <= set(early.columns)
    assert early.loc["Accelerating", "pe_ratio"] == 18.0
    assert early.loc["Accelerating", "revenue_growth_yoy"] == pytest.approx(0.08)
    assert early.loc["Accelerating", "coverage"] == "ok"
    # The September vintage exists but is later than the August as_of.
    assert early.loc["Decelerating", "pe_ratio"] is None
    assert early.loc["Decelerating", "revenue_growth_yoy"] is None
    assert early.loc["Decelerating", "coverage"] == "not-yet-published"

    late = sector_snapshot(
        prices, bench, fundamentals=_fundamentals(), as_of=_as_of(2025, 10)
    )
    assert late.loc["Accelerating", "pe_ratio"] == 24.0
    assert late.loc["Accelerating", "revenue_growth_yoy"] == pytest.approx(0.12)
    assert late.loc["Decelerating", "pe_ratio"] == 12.0
    assert late.loc["Decelerating", "coverage"] == "ok"


def test_missing_fundamentals_keeps_none_with_coverage() -> None:
    prices, bench = _sector_prices()
    snapshot = sector_snapshot(
        prices, bench, fundamentals=_fundamentals(), as_of=_as_of(2025, 8)
    )

    missing = snapshot.loc["Benchmark", ["pe_ratio", "revenue_growth_yoy"]]
    assert missing.isna().all()
    assert (missing != 0.0).all(), "the new columns must not be swept into fillna(0.0)"
    assert snapshot.loc["Benchmark", "coverage"] == "missing"
    # The pre-existing v1 columns keep their documented fill behaviour.
    assert snapshot[["rs_ratio", "rs_momentum", "breadth"]].notna().all().all()


def test_existing_fixture_quadrants_are_unchanged() -> None:
    prices, bench = _sector_prices()
    snapshot = sector_snapshot(prices, bench)

    assert snapshot["quadrant"].to_dict() == {
        "Accelerating": "leading",
        "Decelerating": "lagging",
        "Benchmark": "leading",
    }


def test_null_fundamentals_and_as_of_are_allowed() -> None:
    prices, bench = _sector_prices()
    snapshot = sector_snapshot(prices, bench, fundamentals=None, as_of=None)

    assert snapshot["pe_ratio"].isna().all()
    assert snapshot["revenue_growth_yoy"].isna().all()
    assert set(snapshot["coverage"]) == {"missing"}

    empty = sector_snapshot(prices, bench, fundamentals=pd.DataFrame(), as_of=None)
    assert empty["pe_ratio"].isna().all()
    assert (empty["coverage"] == "missing").all()

    # A nullable cell is accepted and reported as partial coverage.
    partial_rows = pd.DataFrame(
        [{"sector": "Accelerating", "pe_ratio": None, "revenue_growth_yoy": 0.04}]
    )
    partial = sector_snapshot(prices, bench, fundamentals=partial_rows, as_of=None)
    assert partial.loc["Accelerating", "pe_ratio"] is None
    assert partial.loc["Accelerating", "coverage"] == "partial"

    # A dated vintage cannot be placed without an as_of view.
    with pytest.raises(ValueError, match="as_of"):
        sector_snapshot(prices, bench, fundamentals=_fundamentals(), as_of=None)


def test_same_inputs_and_as_of_are_deterministic() -> None:
    prices, bench = _sector_prices()
    as_of = _as_of(2025, 10)
    rows = _fundamentals()

    first = sector_snapshot(prices, bench, fundamentals=rows, as_of=as_of)
    second = sector_snapshot(
        prices.copy(), bench.copy(), fundamentals=rows.copy(), as_of=as_of
    )
    reordered = sector_snapshot(
        prices,
        bench,
        fundamentals=rows.iloc[::-1].reset_index(drop=True),
        as_of=as_of,
    )

    pd.testing.assert_frame_equal(first, second)
    pd.testing.assert_frame_equal(first, reordered)
    assert first.attrs["skipped_fundamentals"] == 0


def test_unlinked_fundamentals_rows_are_skipped_and_counted() -> None:
    prices, bench = _sector_prices()
    rows = pd.concat(
        [
            _fundamentals(),
            pd.DataFrame(
                [
                    {
                        "sector": "Orphan",
                        "pe_ratio": 9.0,
                        "revenue_growth_yoy": 0.01,
                        "published_at": _as_of(2025, 6),
                    },
                    {
                        "sector": None,
                        "pe_ratio": 9.0,
                        "revenue_growth_yoy": 0.01,
                        "published_at": _as_of(2025, 6),
                    },
                ]
            ),
        ],
        ignore_index=True,
    )

    snapshot = sector_snapshot(
        prices, bench, fundamentals=rows, as_of=_as_of(2025, 8)
    )

    assert snapshot.attrs["skipped_fundamentals"] == 2
    assert "Orphan" not in snapshot.index


def test_negative_price_raises_typed_error_naming_sector_and_field() -> None:
    prices, bench = _sector_prices()
    rows = pd.DataFrame(
        [
            {
                "sector": "Accelerating",
                "price": -1.0,
                "eps": 2.0,
                "published_at": _as_of(2025, 6),
            }
        ]
    )

    with pytest.raises(SectorFundamentalsError) as caught:
        sector_snapshot(prices, bench, fundamentals=rows, as_of=_as_of(2025, 8))

    assert caught.value.sector == "Accelerating"
    assert caught.value.field == "price"
    assert "Accelerating" in str(caught.value)
    assert "price" in str(caught.value)


def test_non_positive_share_count_raises_typed_error() -> None:
    prices, bench = _sector_prices()
    rows = pd.DataFrame(
        [
            {
                "sector": "Decelerating",
                "shares_outstanding": 0.0,
                "published_at": _as_of(2025, 6),
            }
        ]
    )

    with pytest.raises(SectorFundamentalsError) as caught:
        sector_snapshot(prices, bench, fundamentals=rows, as_of=_as_of(2025, 8))

    assert caught.value.sector == "Decelerating"
    assert caught.value.field == "shares_outstanding"


def test_pe_ratio_is_derived_from_price_and_eps_when_absent() -> None:
    prices, bench = _sector_prices()
    rows = pd.DataFrame(
        [
            {
                "sector": "Accelerating",
                "price": 40.0,
                "eps": 2.0,
                "revenue_growth_yoy": 0.05,
                "published_at": _as_of(2025, 6),
            }
        ]
    )

    snapshot = sector_snapshot(
        prices, bench, fundamentals=rows, as_of=_as_of(2025, 8)
    )

    assert snapshot.loc["Accelerating", "pe_ratio"] == pytest.approx(20.0)
    assert snapshot.loc["Accelerating", "coverage"] == "ok"


def _jdk_fixture(periods: int = 100) -> tuple[pd.DataFrame, pd.Series]:
    index = pd.date_range("2025-01-01", periods=periods, freq="D")
    step = np.arange(periods, dtype=float)
    bench = pd.Series(np.full(periods, 100.0), index=index)
    prices = pd.DataFrame(
        {
            "Leader": 100.0 + 0.01 * step * step,
            "Laggard": 200.0 - step,
        },
        index=index,
    )
    return prices, bench


def _reference_trailing_wma(values: np.ndarray) -> np.ndarray:
    weights = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    smoothed = np.full(len(values), np.nan)
    for end in range(4, len(values)):
        window = values[end - 4 : end + 1]
        if np.isfinite(window).all():
            smoothed[end] = float(np.dot(window, weights) / weights.sum())
    return smoothed


def _reference_rrg_jdk(
    prices: pd.DataFrame, benchmark: pd.Series, window: int, momentum_window: int
) -> pd.DataFrame:
    """Derive smoothed RRG values from raw prices, independently of sector.py."""
    bench = benchmark.reindex(prices.index).ffill().to_numpy(dtype=float)
    rows: dict[str, dict[str, float]] = {}
    for sector in prices.columns:
        rs = prices[sector].to_numpy(dtype=float) / bench
        ratio = np.full(len(rs), np.nan)
        for end in range(window - 1, len(rs)):
            rolling = rs[end - window + 1 : end + 1]
            if np.isfinite(rolling).all():
                mean = rolling.mean()
                if mean != 0.0:
                    ratio[end] = 100.0 * rs[end] / mean
        momentum = np.full(len(rs), np.nan)
        for end in range(momentum_window, len(rs)):
            prior = ratio[end - momentum_window]
            if np.isfinite(ratio[end]) and np.isfinite(prior) and prior != 0.0:
                momentum[end] = 100.0 * ratio[end] / prior
        rows[sector] = {
            "rs_ratio": _reference_trailing_wma(ratio)[-1],
            "rs_momentum": _reference_trailing_wma(momentum)[-1],
        }
    return pd.DataFrame.from_dict(rows, orient="index")


def test_rrg_jdk_matches_hand_computed_trailing_wma_fixture() -> None:
    prices, bench = _jdk_fixture()
    result = rrg_coordinates(prices, bench, smoothing="jdk")
    expected = _reference_rrg_jdk(prices, bench, window=63, momentum_window=21)

    # The final point uses only the five observations ending there. A centered
    # or forward window is NaN at the final point and would classify neutral.
    assert result.index.tolist() == ["Leader", "Laggard"]
    for sector in ("Leader", "Laggard"):
        assert result.loc[sector, "rs_ratio"] == pytest.approx(
            expected.loc[sector, "rs_ratio"]
        )
        assert result.loc[sector, "rs_momentum"] == pytest.approx(
            expected.loc[sector, "rs_momentum"]
        )
    assert result[["rs_ratio", "rs_momentum"]].notna().all().all()
    assert result["quadrant"].to_dict() == {
        "Leader": "leading",
        "Laggard": "lagging",
    }


def test_default_rrg_output_is_byte_identical_to_pre_change_fixture() -> None:
    prices, bench = _sector_prices()
    default = rrg_coordinates(prices, bench)
    expected = pd.DataFrame(
        {
            "rs_ratio": [133.70054811129378, 72.19131863388552, 100.0],
            "rs_momentum": [103.61846043715097, 95.00345547744249, 100.0],
            "quadrant": ["leading", "lagging", "leading"],
        },
        index=pd.Index(["Accelerating", "Decelerating", "Benchmark"], name="sector"),
    )

    pd.testing.assert_frame_equal(default, rrg_coordinates(prices, bench, smoothing="none"))
    # Cross-runner float rounding can differ by one ULP in rs_ratio (e.g.
    # 72.1913186338855 vs 72.19131863388552); compare within a tight tolerance
    # instead of exact frame equality. Reproductions: #1132, #1133, #1138, #1141.
    pd.testing.assert_frame_equal(default, expected, check_exact=False, rtol=1e-12)


def test_rrg_jdk_fewer_than_five_ratio_observations_is_nan_and_neutral() -> None:
    prices, bench = _jdk_fixture(periods=66)
    result = rrg_coordinates(prices, bench, smoothing="jdk")

    assert result[["rs_ratio", "rs_momentum"]].isna().all().all()
    assert (result["quadrant"] == "neutral").all()


def test_rrg_jdk_fewer_than_five_momentum_observations_is_nan_and_neutral() -> None:
    prices, bench = _jdk_fixture(periods=87)
    result = rrg_coordinates(prices, bench, smoothing="jdk")

    assert result["rs_ratio"].notna().all()
    assert result["rs_momentum"].isna().all()
    assert (result["quadrant"] == "neutral").all()


def test_invalid_smoothing_raises_typed_error_naming_accepted_values() -> None:
    prices, bench = _sector_prices()
    for invalid in ("ewma", "", "JDK"):
        with pytest.raises(SectorSmoothingError) as caught:
            rrg_coordinates(prices, bench, smoothing=invalid)
        assert "none" in str(caught.value)
        assert "jdk" in str(caught.value)
    with pytest.raises(SectorSmoothingError):
        sector_snapshot(prices, bench, smoothing="invalid")


def test_sector_snapshot_forwards_smoothing_and_keeps_axis_fill() -> None:
    prices, bench = _sector_prices()
    default = sector_snapshot(prices, bench)
    explicit_none = sector_snapshot(prices, bench, smoothing="none")
    pd.testing.assert_frame_equal(default, explicit_none)

    smoothed = sector_snapshot(prices, bench, smoothing="jdk")
    direct = rrg_coordinates(prices, bench, smoothing="jdk")
    for column in ("rs_ratio", "rs_momentum", "quadrant"):
        pd.testing.assert_series_equal(smoothed[column], direct[column])

    short = sector_snapshot(prices.iloc[:66], bench.iloc[:66], smoothing="jdk")
    assert (short["rs_ratio"] == 100.0).all()
    assert (short["rs_momentum"] == 100.0).all()
    assert (short["quadrant"] == "neutral").all()


def test_rrg_jdk_is_deterministic_across_pythonhashseed() -> None:
    script = """
import numpy as np
import pandas as pd
from janus.analysis.sector import rrg_coordinates

index = pd.date_range("2025-01-01", periods=100, freq="D")
step = np.arange(100, dtype=float)
bench = pd.Series(np.full(100, 100.0), index=index)
prices = pd.DataFrame({"Leader": 100.0 + 0.01 * step * step, "Laggard": 200.0 - step}, index=index)
print(rrg_coordinates(prices, bench, smoothing="jdk").to_json(orient="split"))
"""
    source_root = str(Path(__file__).resolve().parents[1] / "core")
    outputs = []
    for seed in ("0", "12345"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = os.pathsep.join(
            [source_root, *filter(None, [env.get("PYTHONPATH")])]
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1]
