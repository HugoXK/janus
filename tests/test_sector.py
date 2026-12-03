from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from janus.analysis.sector import (
    SectorFundamentalsError,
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
