"""#123 — macro sensitivity: vintage-aware factor series and OLS betas."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from janus.analysis.macro_betas import (
    MacroBetaConfig,
    MacroBetaDataError,
    MacroBetaError,
    MacroBetaInputError,
    MacroBetaSeriesMissing,
    FactorSpec,
    load_factor_series,
    macro_betas,
)
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

UTC = timezone.utc
AS_OF = datetime(2025, 5, 7, tzinfo=UTC)
SESSIONS = pd.date_range("2025-01-01", periods=90, freq="B")
FRESH = "2025-05-01"
STALE = "2024-12-01"


def _macro_point(
    store: JanusStore,
    obs_id: str,
    *,
    series: str,
    published: datetime,
    period: str,
    value: float,
) -> None:
    """One stored vintage: ``published`` says when, ``period`` says what it describes."""

    store.insert_observation(
        Observation(
            id=obs_id,
            entity_id=series,
            kind=ObservationKind.macro,
            source="fred",
            published_at=published,
            observed_at=published,
            value={"series_id": series, "date": period, "value": value},
            unit="index",
            raw_hash=f"hash:{obs_id}",
        )
    )


def _macro(
    store: JanusStore,
    obs_id: str,
    *,
    series: str,
    published: datetime,
    value: float,
    period: str | None = None,
) -> None:
    _macro_point(
        store,
        obs_id,
        series=series,
        published=published,
        period=period if period is not None else published.date().isoformat(),
        value=value,
    )


def _factor(name: str, values, *, latest: str = FRESH, mode: str = "published", superseded: int = 0):
    series = pd.Series(np.asarray(values, dtype=float), index=SESSIONS, name=name)
    series.attrs["latest_release_date"] = latest
    series.attrs["mode"] = mode
    series.attrs["superseded_vintages"] = superseded
    return series


def _prices(returns: dict[str, np.ndarray], *, benchmark: str | None = None):
    data: dict[str, np.ndarray] = {}
    for symbol, series in returns.items():
        data[symbol] = 100.0 * np.cumprod(1.0 + np.asarray(series, dtype=float))
    if benchmark is not None:
        data[benchmark] = 100.0 * np.cumprod(
            1.0 + np.asarray(returns[benchmark], dtype=float)
        )
    return pd.DataFrame(data, index=SESSIONS)


def _load_store(tmp_path) -> JanusStore:
    path = tmp_path / "macro.db"
    store = JanusStore(path)
    _macro(store, "r1", series="DGS10", published=datetime(2025, 1, 10, tzinfo=UTC), value=4.0)
    _macro(store, "r2", series="DGS10", published=datetime(2025, 2, 10, tzinfo=UTC), value=4.2)
    _macro(store, "r3", series="DGS10", published=datetime(2025, 3, 10, tzinfo=UTC), value=4.1)
    _macro(store, "r4", series="DGS10", published=datetime(2025, 3, 10, 12, tzinfo=UTC), value=4.15)
    return store


def test_loader_dedupes_a_release_date_and_counts_superseded(tmp_path) -> None:
    store = _load_store(tmp_path)
    series = load_factor_series(
        store, [FactorSpec("rates", "DGS10")], as_of=AS_OF
    )["rates"]

    assert list(series.index.strftime("%Y-%m-%d")) == ["2025-02-10", "2025-03-10"]
    assert series.tolist() == pytest.approx([0.2, -0.05])
    assert series.attrs["superseded_vintages"] == 1
    assert series.attrs["latest_release_date"] == "2025-03-10"


def test_loader_applies_pct_and_honours_the_vintage_clock(tmp_path) -> None:
    store = _load_store(tmp_path)
    before = load_factor_series(
        store, [FactorSpec("rates", "DGS10", "pct")], as_of=AS_OF
    )["rates"]
    assert before.tolist() == pytest.approx([4.2 / 4.0 - 1.0, 4.15 / 4.2 - 1.0])

    early = load_factor_series(
        store, [FactorSpec("rates", "DGS10", "pct")], as_of=datetime(2025, 3, 1, tzinfo=UTC)
    )["rates"]
    assert early.tolist() == pytest.approx([4.2 / 4.0 - 1.0])
    assert early.attrs["latest_release_date"] == "2025-02-10"


def test_one_vintage_with_many_periods_keeps_the_series_usable(tmp_path) -> None:
    """One ALFRED pull carries many reference periods at a single ``published_at``.

    Keying by publication day collapsed those rows to zero usable points; keying by
    period keeps them, and the several period changes that become knowable on the
    same release day aggregate into that day's factor change.
    """

    store = JanusStore(tmp_path / "vintage.db")
    published = datetime(2025, 4, 1, tzinfo=UTC)
    for index, period in enumerate(("2024-10-01", "2024-11-01", "2024-12-01", "2025-01-01")):
        _macro_point(
            store,
            f"one-pull-{index}",
            series="DGS10",
            published=published,
            period=period,
            value=4.0 + 0.1 * index,
        )

    series = load_factor_series(store, [FactorSpec("rates", "DGS10")], as_of=AS_OF)["rates"]

    assert list(series.index.strftime("%Y-%m-%d")) == ["2025-04-01"]
    assert series.tolist() == pytest.approx([0.3])
    assert series.attrs["superseded_vintages"] == 0
    assert series.attrs["latest_release_date"] == "2025-04-01"

    pct = load_factor_series(
        store, [FactorSpec("rates", "DGS10", "pct")], as_of=AS_OF
    )["rates"]
    assert pct.tolist() == pytest.approx([4.3 / 4.0 - 1.0])


def test_two_vintages_of_one_period_pick_the_visible_one(tmp_path) -> None:
    store = JanusStore(tmp_path / "vintage.db")
    _macro(store, "jan", series="DGS10", published=datetime(2025, 2, 1, tzinfo=UTC),
           period="2025-01-01", value=4.0)
    _macro(store, "feb", series="DGS10", published=datetime(2025, 3, 1, tzinfo=UTC),
           period="2025-02-01", value=4.2)
    _macro(store, "feb-revised", series="DGS10", published=datetime(2025, 4, 1, tzinfo=UTC),
           period="2025-02-01", value=4.5)

    before = load_factor_series(
        store, [FactorSpec("rates", "DGS10")], as_of=datetime(2025, 3, 15, tzinfo=UTC)
    )["rates"]
    visible = load_factor_series(
        store, [FactorSpec("rates", "DGS10")], as_of=AS_OF
    )["rates"]

    assert list(before.index.strftime("%Y-%m-%d")) == ["2025-03-01"]
    assert before.tolist() == pytest.approx([0.2])
    assert before.attrs["superseded_vintages"] == 0
    assert list(visible.index.strftime("%Y-%m-%d")) == ["2025-04-01"]
    assert visible.tolist() == pytest.approx([0.5])
    assert visible.attrs["superseded_vintages"] == 1
    assert visible.attrs["latest_release_date"] == "2025-04-01"


def test_loader_names_a_missing_series(tmp_path) -> None:
    store = _load_store(tmp_path)
    with pytest.raises(MacroBetaSeriesMissing, match="UNKNOWN"):
        load_factor_series(store, [FactorSpec("x", "UNKNOWN")], as_of=AS_OF)


def test_loader_rejects_naive_as_of_and_unknown_mode(tmp_path) -> None:
    store = _load_store(tmp_path)
    with pytest.raises(MacroBetaInputError, match="timezone-aware"):
        load_factor_series(store, [FactorSpec("rates", "DGS10")], as_of=datetime(2025, 5, 1))
    with pytest.raises(MacroBetaInputError, match="mode"):
        load_factor_series(
            store, [FactorSpec("rates", "DGS10")], as_of=AS_OF, mode="latest"
        )


def test_ols_recovers_a_known_linear_relationship() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    second = 0.02 * np.sin(np.arange(count) * 0.7)
    returns = {"AAA": 2.0 * first - 0.5 * second}
    prices = _prices(returns)
    factors = {
        "rates": _factor("rates", first),
        "usd": _factor("usd", second),
    }
    report = macro_betas(
        prices,
        factors,
        as_of=AS_OF,
        factors=[FactorSpec("rates", "DGS10"), FactorSpec("usd", "DTWEXBGS")],
    )

    assert [(row.kind, row.name, row.factor) for row in report.rows] == [
        ("entity", "AAA", "rates"),
        ("entity", "AAA", "usd"),
    ]
    by_factor = {row.factor: row for row in report.rows}
    assert by_factor["rates"].beta == pytest.approx(2.0, abs=1e-9)
    assert by_factor["usd"].beta == pytest.approx(-0.5, abs=1e-9)
    assert by_factor["rates"].r2 == pytest.approx(1.0, abs=1e-9)
    assert by_factor["rates"].n == count - 1
    assert by_factor["rates"].status == "ok"
    payload = report.to_dict()
    assert payload["provenance"]["config"]["window"] == 126
    assert payload["provenance"]["not_a_forecast"]


def test_output_is_byte_identical_and_order_independent() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    second = 0.02 * np.sin(np.arange(count) * 0.7)
    prices = _prices({"AAA": 2.0 * first - 0.5 * second, "BBB": first + 0.1 * second})
    factors = {"rates": _factor("rates", first), "usd": _factor("usd", second)}
    factors_reversed = {"usd": factors["usd"], "rates": factors["rates"]}
    spec = [FactorSpec("rates", "DGS10"), FactorSpec("usd", "DTWEXBGS")]

    first_run = macro_betas(prices, factors, as_of=AS_OF, factors=spec)
    second_run = macro_betas(prices, factors, as_of=AS_OF, factors=spec)
    shuffled = macro_betas(prices[["BBB", "AAA"]], factors_reversed, as_of=AS_OF, factors=spec)

    assert json.dumps(first_run.to_dict()) == json.dumps(second_run.to_dict())
    assert json.dumps(first_run.to_dict()) == json.dumps(shuffled.to_dict())
    assert first_run.beta_hash() == shuffled.beta_hash()


def test_as_of_hides_later_bars_and_revisions(tmp_path) -> None:
    store = _load_store(tmp_path)
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    prices = _prices({"AAA": first})
    spec = [FactorSpec("rates", "DGS10")]

    before = macro_betas(
        prices,
        load_factor_series(store, spec, as_of=AS_OF),
        as_of=AS_OF,
        factors=spec,
    )
    _macro(
        store,
        "late-revision",
        series="DGS10",
        published=datetime(2025, 6, 1, tzinfo=UTC),
        value=9.9,
    )
    after_revision = macro_betas(
        prices,
        load_factor_series(store, spec, as_of=AS_OF),
        as_of=AS_OF,
        factors=spec,
    )
    future_prices = prices.copy()
    future_prices.loc[pd.Timestamp("2025-05-08")] = 120.0
    after_bar = macro_betas(
        future_prices,
        load_factor_series(store, spec, as_of=AS_OF),
        as_of=AS_OF,
        factors=spec,
    )

    assert json.dumps(before.to_dict()) == json.dumps(after_revision.to_dict())
    assert json.dumps(before.to_dict()) == json.dumps(after_bar.to_dict())


def test_short_history_is_insufficient_not_zero() -> None:
    short = SESSIONS[:30]
    returns = np.linspace(-0.01, 0.01, len(short))
    prices = pd.DataFrame({"AAA": 100.0 * np.cumprod(1.0 + returns)}, index=short)
    factor = pd.Series(returns, index=short, name="rates")
    factor.attrs["latest_release_date"] = FRESH

    report = macro_betas(
        prices, {"rates": factor}, as_of=datetime(2025, 2, 12, tzinfo=UTC),
        factors=[FactorSpec("rates", "DGS10")],
    )

    (row,) = report.rows
    assert row.status == "insufficient_history"
    assert row.beta is None
    assert row.n == len(short) - 1


def test_zero_close_raises_instead_of_reporting_nan() -> None:
    """A zero close makes ``pct_change`` infinite; that row must not say ``ok``."""

    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    prices = _prices({"AAA": first})
    prices.iloc[40, 0] = 0.0

    with pytest.raises(MacroBetaDataError) as caught:
        macro_betas(
            prices,
            {"rates": _factor("rates", first)},
            as_of=AS_OF,
            factors=[FactorSpec("rates", "DGS10")],
        )

    message = str(caught.value)
    assert "AAA" in message
    assert "non-finite" in message
    assert SESSIONS[41].strftime("%Y-%m-%d") in message


def test_collinear_factors_raise_and_name_the_pair() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    prices = _prices({"AAA": 2.0 * first})
    factors = {"rates": _factor("rates", first), "usd": _factor("usd", 2.0 * first)}

    with pytest.raises(MacroBetaError, match="rates.*usd") as caught:
        macro_betas(
            prices,
            factors,
            as_of=AS_OF,
            factors=[FactorSpec("rates", "DGS10"), FactorSpec("usd", "DTWEXBGS")],
        )
    assert "collinear" in str(caught.value)


def test_stale_factor_is_flagged_and_warned() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    prices = _prices({"AAA": 2.0 * first})
    factors = {"rates": _factor("rates", first, latest=STALE)}

    report = macro_betas(
        prices, factors, as_of=AS_OF, factors=[FactorSpec("rates", "DGS10")]
    )

    assert report.rows[0].stale is True
    assert report.rows[0].status == "ok"
    assert report.warnings and "stale" in report.warnings[0]


def test_sector_rows_use_an_explicit_mapping() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    returns = {
        "AAA": 2.0 * first,
        "BBB": 2.0 * first,
        "CCC": first,
    }
    prices = _prices(returns)
    factors = {"rates": _factor("rates", first)}

    report = macro_betas(
        prices,
        factors,
        as_of=AS_OF,
        factors=[FactorSpec("rates", "DGS10")],
        sector_of={"AAA": "tech", "BBB": "tech", "CCC": "energy"},
    )

    sectors = [row for row in report.rows if row.kind == "sector"]
    assert [(row.name, row.factor) for row in sectors] == [
        ("energy", "rates"),
        ("tech", "rates"),
    ]
    assert sorted(row.beta for row in sectors) == pytest.approx([1.0, 2.0])
    assert report.provenance["sector_excluded_sessions"] == {"energy": 0, "tech": 0}


def test_sector_mapping_errors_name_the_symbol() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    prices = _prices({"AAA": 2.0 * first, "BBB": first})
    factors = {"rates": _factor("rates", first)}

    with pytest.raises(MacroBetaInputError, match="BBB"):
        macro_betas(
            prices, factors, as_of=AS_OF, factors=[FactorSpec("rates", "DGS10")],
            sector_of={"AAA": "tech"},
        )
    with pytest.raises(MacroBetaInputError, match="ZZZ"):
        macro_betas(
            prices, factors, as_of=AS_OF, factors=[FactorSpec("rates", "DGS10")],
            sector_of={"AAA": "tech", "BBB": "tech", "ZZZ": "tech"},
        )


def test_benchmark_turns_the_target_into_excess_return() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    market = np.linspace(0.0, 0.02, count)
    prices = _prices({"AAA": 2.0 * first + market, "SPY": market}, benchmark="SPY")
    factors = {"rates": _factor("rates", first)}

    report = macro_betas(
        prices, factors, as_of=AS_OF, factors=[FactorSpec("rates", "DGS10")],
        benchmark="SPY",
    )

    assert [row.name for row in report.rows] == ["AAA"]
    assert report.rows[0].beta == pytest.approx(2.0, abs=1e-9)
    assert report.provenance["benchmark"] == "SPY"


def test_missing_factor_series_and_duplicate_names_are_rejected() -> None:
    count = len(SESSIONS)
    first = np.linspace(-0.01, 0.01, count)
    prices = _prices({"AAA": first})

    with pytest.raises(MacroBetaInputError, match="missing"):
        macro_betas(
            prices, {}, as_of=AS_OF, factors=[FactorSpec("rates", "DGS10")]
        )
    with pytest.raises(MacroBetaInputError, match="unique"):
        macro_betas(
            prices,
            {"rates": _factor("rates", first)},
            as_of=AS_OF,
            factors=[FactorSpec("rates", "DGS10"), FactorSpec("rates", "DGS10")],
        )
    with pytest.raises(MacroBetaInputError, match="at least one factor"):
        macro_betas(prices, {}, as_of=AS_OF, factors=[])
    with pytest.raises(MacroBetaInputError, match="timezone-aware"):
        macro_betas(prices, {}, as_of=datetime(2025, 5, 1), factors=[])


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"window": 1}, "window"),
        ({"min_observations": 1}, "min_observations"),
        ({"window": 10, "min_observations": 20}, "cannot exceed"),
        ({"max_staleness_days": -1}, "staleness"),
    ],
)
def test_config_validation(kwargs: dict, needle: str) -> None:
    with pytest.raises(MacroBetaInputError, match=needle):
        MacroBetaConfig(**kwargs)


def test_factor_spec_validation() -> None:
    with pytest.raises(MacroBetaInputError, match="transform"):
        FactorSpec("rates", "DGS10", "level")
    with pytest.raises(MacroBetaInputError, match="series_id"):
        FactorSpec("rates", " ")
    with pytest.raises(MacroBetaInputError, match="name"):
        FactorSpec(" ", "DGS10")
