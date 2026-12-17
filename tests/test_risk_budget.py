"""Book-level risk budget (#134 slice 1)."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from janus.portfolio.risk_budget import (
    BudgetInputError,
    InsufficientHistory,
    _shrink_covariance,
    risk_budget,
)

AS_OF = datetime(2026, 3, 2, tzinfo=timezone.utc)


def _panel(patterns: dict[str, list[float]], *, sessions: int = 80) -> pd.DataFrame:
    """A close panel whose daily returns follow each symbol's pattern exactly."""

    dates = pd.bdate_range(end="2026-02-27", periods=sessions + 1, tz="UTC")
    columns = {}
    for symbol, pattern in patterns.items():
        returns = [pattern[index % len(pattern)] for index in range(sessions)]
        closes = [100.0]
        for change in returns:
            closes.append(closes[-1] * (1.0 + change))
        columns[symbol] = closes
    return pd.DataFrame(columns, index=dates)


# Two independent series: A moves on even days, B on odd days, so the sample
# covariance is diagonal and every term below is arithmetic, not a fit.
A_PATTERN = [0.01, 0.0, -0.01, 0.0]
B_PATTERN = [0.0, 0.02, 0.0, -0.02]


def _book(tmp_path=None, **overrides):
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    kwargs = dict(
        forecasts={"AAA": 0.70, "BBB": 0.60},
        prices=prices,
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=1.0,
        max_weight=1.0,
        budget_weight=1.0,
        min_notional=0.0,
    )
    kwargs.update(overrides)
    return risk_budget(**kwargs)


def test_covariance_and_risk_contributions_match_the_hand_fixture() -> None:
    report = _book()

    weights = pd.Series({name.symbol: name.weight for name in report.names})
    returns = pd.DataFrame(
        {
            symbol: _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})[symbol]
            .pct_change()
            .dropna()
            for symbol in weights.index
        }
    )
    covariance = returns.cov()
    block = covariance.loc[weights.index, weights.index]
    expected_sigma = math.sqrt(float(weights @ block @ weights))
    expected = (block @ weights) * weights / (weights @ block @ weights).sum()

    assert report.sigma_p == pytest.approx(expected_sigma, abs=1e-12)
    for name in report.names:
        assert name.risk_contribution == pytest.approx(
            float(expected[name.symbol]), abs=1e-12
        )
    assert sum(name.risk_contribution for name in report.names) == pytest.approx(
        1.0, abs=1e-12
    )


def test_the_same_call_twice_is_byte_identical_and_hash_is_recomputable() -> None:
    first = _book()
    second = _book()

    assert first.to_dict() == second.to_dict()
    payload = first.to_dict()
    digest = payload.pop("budget_hash")
    # The rule the module documents: a key the caller did not exercise is not
    # in the digest, so a default report keeps slice 1's bytes.
    if not payload["shrinkage_applied"]:
        payload.pop("shrinkage_applied")
    if not payload["sector_weights"]:
        payload.pop("sector_weights")
    recomputed = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert digest == recomputed


def test_bars_after_as_of_cannot_move_the_budget() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    spiked = prices.copy()
    future = pd.DataFrame(
        {"AAA": [10_000.0], "BBB": [10_000.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-03-03", tz="UTC")]),
    )
    spiked = pd.concat([spiked, future])

    baseline = _book(prices=prices).to_dict()
    after = _book(prices=spiked).to_dict()

    assert after["names"] == baseline["names"]
    assert after["sigma_p"] == baseline["sigma_p"]


def test_naive_as_of_is_refused() -> None:
    with pytest.raises(BudgetInputError, match="timezone-aware"):
        _book(as_of=datetime(2026, 3, 2))


def test_a_panel_that_starts_after_as_of_names_the_first_bar() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    with pytest.raises(BudgetInputError) as error:
        _book(prices=prices, as_of=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert "2020-01-01" in str(error.value)


def test_a_thin_history_is_insufficient_and_names_the_symbol() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    with pytest.raises(InsufficientHistory) as error:
        _book(prices=prices.iloc[-30:])
    message = str(error.value)
    assert "AAA" in message or "BBB" in message
    assert "60" in message


def test_a_flat_series_is_refused_instead_of_zero_volatility() -> None:
    prices = _panel({"AAA": [0.0], "BBB": B_PATTERN})
    with pytest.raises(InsufficientHistory) as error:
        _book(prices=prices)
    assert "AAA" in str(error.value)


def test_drawdown_over_budget_scales_every_weight() -> None:
    scaled = _book(drawdown_budget=0.01)
    assert scaled.status == "drawdown_scaled"
    assert scaled.scale < 1.0
    assert scaled.scale == pytest.approx(0.01 / scaled.drawdown_proxy, rel=1e-12)
    unscaled = _book(drawdown_budget=1.0)
    assert unscaled.scale == 1.0
    for scaled_name, plain_name in zip(scaled.names, unscaled.names):
        assert scaled_name.weight == pytest.approx(
            plain_name.weight * scaled.scale, rel=1e-12
        )
        assert scaled_name.weight <= plain_name.weight


def test_weights_never_exceed_one_and_the_rest_is_cash() -> None:
    report = _book()
    total = sum(name.weight for name in report.names)
    assert total <= 1.0
    assert report.cash_weight == pytest.approx(1.0 - total, abs=1e-12)


def test_capacity_caps_the_weight_at_the_participation_notional() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    volumes = pd.DataFrame(
        {"AAA": 10.0, "BBB": 1e9}, index=prices.index
    )  # AAA ADV is tiny: ~1000 USD
    report = _book(prices=prices, volumes=volumes, participation_rate=0.10)

    aaa = next(name for name in report.names if name.symbol == "AAA")
    assert aaa.status == "capacity_capped"
    assert aaa.capacity_weight == pytest.approx(0.10 * aaa.adv_usd / 1_000_000.0)
    assert aaa.weight <= aaa.capacity_weight + 1e-12


def test_zero_edge_is_a_normal_result_not_an_error() -> None:
    report = _book(forecasts={"AAA": 0.50, "BBB": 0.40})
    assert report.status == "zero_edge"
    assert all(name.status == "zero_edge" for name in report.names)
    assert all(name.weight == 0.0 and name.shares == 0 for name in report.names)
    assert report.cash_weight == 1.0


def test_concentration_warns_without_cutting() -> None:
    report = _book(forecasts={"AAA": 0.99, "BBB": 0.51}, max_weight=1.0)
    assert report.status == "concentration"
    assert report.max_contribution > 0.5
    assert any(name.weight > 0 for name in report.names)


def test_bad_parameters_are_named() -> None:
    for overrides, needle in (
        ({"drawdown_budget": 0.0}, "drawdown_budget"),
        ({"equity": 0.0}, "equity"),
        ({"confidence": 1.0}, "confidence"),
        ({"horizon_days": 0}, "horizon_days"),
        ({"max_weight": 0.0}, "max_weight"),
        ({"forecasts": {}}, "forecasts"),
    ):
        with pytest.raises(BudgetInputError, match=needle):
            _book(**overrides)


def test_a_symbol_missing_from_the_panel_is_named() -> None:
    with pytest.raises(BudgetInputError, match="CCC"):
        _book(forecasts={"AAA": 0.7, "CCC": 0.7})



def test_a_book_that_sums_past_one_is_scaled_to_full_investment() -> None:
    # Fifteen names at the default 10% cap with p=0.90 want 150% of equity.
    names = {f"S{index:02d}": [0.0001, -0.0001, 0.0001, -0.0001] for index in range(15)}
    prices = _panel(names)
    report = risk_budget(
        {symbol: 0.90 for symbol in names},
        prices,
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=1.0,
    )

    assert report.status == "gross_scaled"
    assert sum(name.weight for name in report.names) <= 1.0
    assert report.cash_weight >= 0.0
    assert report.scale < 1.0
    assert sum(name.notional for name in report.names) <= 1_000_000.0


def test_sigma_p_describes_the_book_the_report_returns() -> None:
    """A gross clamp must be inside the volatility, not beside it.

    `sigma_p` is not scale-invariant, so measuring it before the clamp
    publishes the risk of a portfolio the report does not hand back — exactly
    the gross factor that was removed from the weights. Recomputed here from
    the returned weights and the same panel covariance, the two must agree, and
    the published figure must be the smaller one.
    """

    names = {f"S{index:02d}": [0.0001, -0.0001, 0.0001, -0.0001] for index in range(15)}
    prices = _panel(names)
    report = risk_budget(
        {symbol: 0.90 for symbol in names},
        prices,
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=1.0,
    )

    assert report.status == "gross_scaled"
    assert report.scale < 1.0
    returns = prices.pct_change(fill_method=None).dropna()
    held = [name.weight for name in report.names]
    covariance = returns.cov().loc[list(names), list(names)]
    recomputed = math.sqrt(float(pd.Series(held, index=list(names)) @ covariance @ pd.Series(held, index=list(names))))
    assert report.sigma_p == pytest.approx(recomputed, rel=1e-12, abs=1e-12)
    # The budget this report claims to respect is the budget of the held book.
    drawdown = report.z_score * report.sigma_p * math.sqrt(report.horizon_days)
    assert report.drawdown_proxy == pytest.approx(drawdown, rel=1e-12, abs=1e-12)
    assert report.drawdown_proxy <= report.drawdown_budget + 1e-12


def test_a_name_below_min_notional_stays_refused() -> None:
    report = _book(
        forecasts={"AAA": 0.51, "BBB": 0.51},
        min_notional=50_000.0,
    )

    for name in report.names:
        assert name.weight == 0.0
        assert name.notional == 0.0
        assert name.shares == 0
        assert name.status == "below_min_notional"
    assert report.cash_weight == 1.0


def test_a_name_dropped_after_scaling_carries_no_risk() -> None:
    """The shares are over the book the report hands back.

    Scaling can push a name below `min_notional` after the weights were
    chosen. Contributions are scale-invariant only while every name stays in
    the book; when one leaves, its share has to be renormalised over the names
    that remain, or the report says "all cash" and "this name is 100% of the
    risk" at the same time.
    """

    report = risk_budget(
        {"AAA": 0.90, "BBB": 0.55},
        _panel({"AAA": A_PATTERN, "BBB": B_PATTERN}),
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=0.0034,
        max_weight=0.5,
        min_notional=30_000.0,
    )

    held = [name for name in report.names if name.weight > 0.0]
    dropped = [name for name in report.names if name.weight == 0.0]
    assert held and dropped, "the fixture must keep one name and drop one"
    assert sum(name.risk_contribution for name in held) == pytest.approx(
        1.0, abs=1e-12
    )
    for name in dropped:
        assert name.risk_contribution == pytest.approx(0.0, abs=1e-12)
    assert sum(name.risk_contribution for name in report.names) == pytest.approx(
        1.0, abs=1e-12
    )


def test_a_fractional_horizon_is_refused() -> None:
    with pytest.raises(BudgetInputError, match="whole number of sessions"):
        _book(horizon_days=1.5)


# --- slice 2: shrinkage and the sector view ---------------------------------


def _returns_frame(patterns: dict[str, list[float]], *, sessions: int = 80) -> pd.DataFrame:
    closes = _panel(patterns, sessions=sessions)
    return closes.pct_change().dropna()


def _expected_shrunk_covariance(returns: pd.DataFrame, shrinkage: float) -> pd.DataFrame:
    """The slice-2 formula, written out again on purpose, without the module."""

    symbols = list(returns.columns)
    n = len(symbols)
    covariance = returns.cov().loc[symbols, symbols]
    sigma = pd.Series({s: math.sqrt(covariance.at[s, s]) for s in symbols})
    correlation = covariance.div(sigma, axis=0).div(sigma, axis=1)
    if n == 1:
        return covariance
    total = math.fsum(float(correlation.at[i, j]) for i in symbols for j in symbols)
    diagonal = math.fsum(float(correlation.at[s, s]) for s in symbols)
    rho_bar = (total - diagonal) / (n * (n - 1))
    shrunk = correlation.copy()
    for i in symbols:
        for j in symbols:
            if i != j:
                shrunk.at[i, j] = (1.0 - shrinkage) * correlation.at[i, j] + shrinkage * rho_bar
    return shrunk.mul(sigma, axis=0).mul(sigma, axis=1)


def test_shrinkage_zero_is_byte_identical_to_the_default_report() -> None:
    default = _book()
    explicit = _book(shrinkage=0.0)

    assert explicit.to_dict() == default.to_dict()
    assert explicit.budget_hash == default.budget_hash
    assert explicit.shrinkage_applied == 0.0


@pytest.mark.parametrize("shrinkage", [-0.1, 1.01, 2.0])
def test_shrinkage_is_validated_into_the_unit_interval(shrinkage: float) -> None:
    with pytest.raises(BudgetInputError, match="shrinkage must be in"):
        _book(shrinkage=shrinkage)


def test_full_shrinkage_replaces_every_correlation_with_the_average() -> None:
    prices = _panel(
        {
            "AAA": A_PATTERN,
            "BBB": B_PATTERN,
            "CCC": [0.005, -0.002, 0.004, -0.001],
        }
    )
    report = _book(
        forecasts={"AAA": 0.70, "BBB": 0.60, "CCC": 0.65},
        prices=prices,
        shrinkage=1.0,
    )

    returns = prices.pct_change().dropna()
    expected_covariance = _expected_shrunk_covariance(returns, 1.0)
    weights = pd.Series({name.symbol: name.weight for name in report.names})
    expected_sigma = math.sqrt(float(weights @ expected_covariance @ weights))

    assert report.shrinkage_applied == 1.0
    assert report.sigma_p == pytest.approx(expected_sigma, abs=1e-12)
    assert report.scale == 1.0


def test_full_shrinkage_moves_every_off_diagonal_and_leaves_the_diagonal_alone() -> None:
    # ``sigma_p`` is one number: a wrong diagonal can cancel a wrong
    # off-diagonal inside it. So the matrix is asserted entry by entry against
    # ``F_ij = sigma_i sigma_j rho_bar``, with ``rho_bar`` recomputed by hand.
    symbols = ["AAA", "BBB", "CCC"]
    prices = _panel(
        {
            "AAA": A_PATTERN,
            "BBB": B_PATTERN,
            "CCC": [0.005, -0.002, 0.004, -0.001],
        }
    )
    returns = prices.pct_change().dropna()
    covariance = returns.cov().loc[symbols, symbols]
    sigma = pd.Series({s: math.sqrt(float(covariance.at[s, s])) for s in symbols})
    correlation = covariance.div(sigma, axis=0).div(sigma, axis=1)
    n = len(symbols)
    # The diagonal is exactly 1.0 by construction, so the off-diagonal sum is
    # the total minus n.
    rho_bar = (math.fsum(float(correlation.at[i, j]) for i in symbols for j in symbols) - n) / (
        n * (n - 1)
    )

    shrunk = _shrink_covariance(covariance, shrinkage=1.0)

    for i in symbols:
        assert shrunk.at[i, i] == pytest.approx(sigma[i] ** 2, abs=1e-15)
        for j in symbols:
            if i != j:
                assert shrunk.at[i, j] == pytest.approx(rho_bar * sigma[i] * sigma[j], abs=1e-15)


def test_half_shrinkage_matches_the_hand_formula() -> None:
    prices = _panel(
        {
            "AAA": A_PATTERN,
            "DDD": [0.008, 0.001, -0.009, 0.001],
        }
    )
    report = _book(
        forecasts={"AAA": 0.70, "DDD": 0.60},
        prices=prices,
        shrinkage=0.5,
    )

    returns = prices.pct_change().dropna()
    expected_covariance = _expected_shrunk_covariance(returns, 0.5)
    weights = pd.Series({name.symbol: name.weight for name in report.names})
    expected_sigma = math.sqrt(float(weights @ expected_covariance @ weights))

    assert report.shrinkage_applied == 0.5
    assert report.sigma_p == pytest.approx(expected_sigma, abs=1e-12)


def test_sector_weights_sum_to_the_book_and_a_dominant_sector_flags_concentration() -> None:
    report = _book(
        forecasts={"AAA": 0.90, "BBB": 0.90},
        sector_of={"AAA": "tech", "BBB": "tech"},
    )

    assert report.status == "concentration"
    assert [item.sector for item in report.sector_weights] == ["tech"]
    sector_total = math.fsum(item.weight for item in report.sector_weights)
    book_total = math.fsum(name.weight for name in report.names)
    assert sector_total == pytest.approx(book_total, abs=1e-12)
    assert sector_total == pytest.approx(1.0 - report.cash_weight, abs=1e-12)


def test_sector_weights_are_reported_when_the_book_is_split() -> None:
    report = _book(
        forecasts={"AAA": 0.70, "BBB": 0.60},
        sector_of={"AAA": "tech", "BBB": "energy"},
    )

    assert [item.sector for item in report.sector_weights] == ["energy", "tech"]
    by_sector = {item.sector: item.weight for item in report.sector_weights}
    by_name = {name.symbol: name.weight for name in report.names}
    assert by_sector["tech"] == pytest.approx(by_name["AAA"], abs=1e-12)
    assert by_sector["energy"] == pytest.approx(by_name["BBB"], abs=1e-12)


def test_a_sector_map_must_cover_the_book_and_name_nothing_else() -> None:
    with pytest.raises(BudgetInputError, match="missing a sector for BBB"):
        _book(sector_of={"AAA": "tech"})
    with pytest.raises(BudgetInputError, match="not in the book: ZZZ"):
        _book(sector_of={"AAA": "tech", "BBB": "energy", "ZZZ": "cash"})


def test_the_default_report_still_hashes_exactly_as_slice_one_did() -> None:
    # The literal below was produced by the slice-1 code at 6483e3c with this
    # same fixture, printed before this PR existed. Comparing two runs of the
    # new code would prove nothing about the bytes that are already stored.
    report = _book()

    assert report.budget_hash == (
        "9622a7730ac7f3cb1b8817709f23b035712a5440e2169611e4190f31ae313164"
    )


def test_a_name_flat_over_the_aligned_window_reports_zero_variance_not_nan() -> None:
    # BBB moves early and halts later; CCC only exists later, so the aligned
    # window is the late one where BBB is flat. BBB's own history still has
    # variance, so the per-name refusal never fires.
    dates = pd.bdate_range(end="2026-02-27", periods=81, tz="UTC")
    aaa = [100.0]
    bbb = [100.0]
    for index in range(80):
        aaa.append(aaa[-1] * (1.0 + A_PATTERN[index % len(A_PATTERN)]))
        step = 0.01 if index < 40 else 0.0
        bbb.append(bbb[-1] * (1.0 + step))
    ccc_closes = {}
    ccc = 50.0
    for index in range(80):
        ccc = ccc * (1.0 + B_PATTERN[index % len(B_PATTERN)])
        if index >= 40:  # CCC only trades from here on, so this is the overlap
            ccc_closes[dates[index + 1]] = ccc
    prices = pd.DataFrame(
        {
            "AAA": aaa,
            "BBB": bbb,
            "CCC": [ccc_closes.get(stamp) for stamp in dates],
        },
        index=dates,
    )

    shrunk = _book(
        forecasts={"AAA": 0.70, "BBB": 0.60, "CCC": 0.65},
        prices=prices,
        shrinkage=0.5,
        min_observations=30,
    )
    plain = _book(
        forecasts={"AAA": 0.70, "BBB": 0.60, "CCC": 0.65},
        prices=prices,
        shrinkage=0.0,
        min_observations=30,
    )

    assert math.isfinite(shrunk.sigma_p) and shrunk.sigma_p > 0.0
    # λ moves the moving names' correlations, so the two numbers are not equal;
    # what must hold is that neither is NaN and the flat name is named.
    assert math.isfinite(plain.sigma_p) and plain.sigma_p > 0.0
    assert shrunk.status == "zero_variance"
    assert "nan" not in json.dumps(shrunk.to_dict())


@pytest.mark.parametrize("shrinkage", [True, "0.5"])
def test_shrinkage_refuses_a_value_that_is_not_a_number(shrinkage) -> None:
    with pytest.raises(BudgetInputError, match="must be a number in"):
        _book(shrinkage=shrinkage)


# --- #912: shrinkage="auto" (Ledoit & Wolf 2004 constant-correlation fit) ----


THREE_PATTERNS = {
    "AAA": A_PATTERN,
    "BBB": B_PATTERN,
    "CCC": [0.005, -0.002, 0.004, -0.001],
}
THREE_FORECASTS = {"AAA": 0.70, "BBB": 0.60, "CCC": 0.65}


def _three_book(**overrides):
    kwargs = dict(
        prices=_panel(THREE_PATTERNS),
        forecasts=THREE_FORECASTS,
    )
    kwargs.update(overrides)
    return _book(**kwargs)


def _reference_ledoit_wolf(returns: pd.DataFrame, *, clip: bool = True) -> float:
    """Independent implementation of Ledoit & Wolf (2004) covCor.

    Computed from the return window alone so the test does not call the
    production helper it checks.
    """

    moving = [
        symbol
        for symbol in returns.columns
        if float(returns[symbol].var(ddof=1)) > 0.0
    ]
    if len(moving) < 3:
        return 0.0
    values = returns[moving].to_numpy(dtype="float64")
    values = values - values.mean(axis=0)
    sample_size = len(values) - 1
    sample = (values.T @ values) / sample_size
    sigma = np.sqrt(np.diag(sample))
    correlation = sample / np.outer(sigma, sigma)
    np.fill_diagonal(correlation, 0.0)
    count = len(moving)
    rho_bar = float(correlation.sum() / (count * (count - 1)))
    target = rho_bar * np.outer(sigma, sigma)
    np.fill_diagonal(target, np.diag(sample))
    gamma = float(np.sum((sample - target) ** 2))
    if gamma <= 0.0:
        return 0.0
    squared = values * values
    moment = (squared.T @ squared) / sample_size
    pi_hat = float(np.sum(moment - sample * sample))
    rho_hat = float(np.trace(moment - sample * sample))
    theta = ((values**3).T @ values) / sample_size - np.diag(sample)[:, None] * sample
    np.fill_diagonal(theta, 0.0)
    ratio = (1.0 / sigma)[:, None] * sigma[None, :]
    rho_hat += rho_bar * float(np.sum(ratio * theta))
    lam = (pi_hat - rho_hat) / (gamma * sample_size)
    if not clip:
        return float(lam)
    return float(min(1.0, max(0.0, lam)))


def _panel_from_returns(
    rows: list[list[float]], symbols: tuple[str, ...] = ("AAA", "BBB", "CCC")
) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-02-27", periods=len(rows) + 1, tz="UTC")
    columns = {}
    for column, symbol in enumerate(symbols):
        closes = [100.0]
        for row in rows:
            closes.append(closes[-1] * (1.0 + row[column]))
        columns[symbol] = closes
    return pd.DataFrame(columns, index=dates)


# Scaled copies of fixtures whose raw covCor intensity is below 0 and above 1;
# every return fits a real price series (1 + r > 0), and the fit is unchanged
# by the common scale factor.
CLIP_LOW_RETURNS = [
    [0.00692, -0.00434, 0.01502],
    [-0.01106, 0.00158, 0.00504],
    [0.00148, 0.00334, 0.02002],
    [-0.00408, 0.00068, 0.01262],
    [-0.02522, 0.01252, -0.2],
    [-0.2, 0.01244, -0.0025],
]
CLIP_HIGH_RETURNS = [
    [0.00902, 0.00308, 0.00506],
    [-0.00502, -0.00852, -0.0093],
    [0.01732, 0.01668, 0.0143],
    [-0.00898, -0.00116, -0.00498],
    [0.00874, 0.01598, 0.01576],
    [0.00526, 0.0016, 0.00722],
]


def test_auto_shrinkage_is_the_reference_ledoit_wolf_intensity() -> None:
    returns = _panel(THREE_PATTERNS).pct_change().dropna()
    expected = _reference_ledoit_wolf(returns)

    report = _three_book(shrinkage="auto")

    # Golden value from a fixture pinned before this PR; the oracle is the
    # independent recomputation, this pin catches a fixture drifting.
    assert expected == pytest.approx(0.91234177215195, abs=1e-12)
    assert 0.0 < report.shrinkage_applied < 1.0
    assert report.shrinkage_applied == pytest.approx(expected, abs=1e-12)
    assert report.to_dict()["shrinkage_applied"] == pytest.approx(expected, abs=1e-12)


def test_auto_shrinkage_is_reproducible_by_hand_with_its_reported_lambda() -> None:
    auto = _three_book(shrinkage="auto")
    manual = _three_book(shrinkage=auto.shrinkage_applied)
    again = _three_book(shrinkage="auto")

    assert auto.to_dict() == manual.to_dict()
    assert auto.budget_hash == manual.budget_hash
    assert again.to_dict() == auto.to_dict()


def test_auto_shrinkage_on_two_names_is_the_default_report() -> None:
    returns = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN}).pct_change().dropna()
    auto = _book(shrinkage="auto")
    default = _book()

    assert _reference_ledoit_wolf(returns) == 0.0
    assert auto.shrinkage_applied == pytest.approx(0.0, abs=1e-12)
    assert auto.to_dict() == default.to_dict()


def test_auto_shrinkage_clips_a_negative_fit_to_zero() -> None:
    rows = CLIP_LOW_RETURNS
    returns = _panel_from_returns(rows).pct_change().dropna()
    raw = _reference_ledoit_wolf(returns, clip=False)
    assert raw < 0.0

    covariance = returns.cov()
    direct = _shrink_covariance(covariance, shrinkage="auto", returns=returns)
    pd.testing.assert_frame_equal(direct, covariance)

    auto = _book(
        prices=_panel_from_returns(rows),
        forecasts=THREE_FORECASTS,
        shrinkage="auto",
        window=6,
        min_observations=2,
    )
    manual = _book(
        prices=_panel_from_returns(rows),
        forecasts=THREE_FORECASTS,
        shrinkage=0.0,
        window=6,
        min_observations=2,
    )
    assert auto.shrinkage_applied == 0.0
    assert auto.to_dict() == manual.to_dict()


def test_auto_shrinkage_clips_a_fit_above_one_to_one() -> None:
    rows = CLIP_HIGH_RETURNS
    returns = _panel_from_returns(rows).pct_change().dropna()
    raw = _reference_ledoit_wolf(returns, clip=False)
    assert raw > 1.0

    covariance = returns.cov().to_numpy()
    sigma = np.sqrt(np.diag(covariance))
    correlation = covariance / np.outer(sigma, sigma)
    np.fill_diagonal(correlation, 0.0)
    rho_bar = float(correlation.sum() / 6.0)
    target = rho_bar * np.outer(sigma, sigma)
    np.fill_diagonal(target, np.diag(covariance))

    direct = _shrink_covariance(
        returns.cov(), shrinkage="auto", returns=returns
    )
    np.testing.assert_allclose(direct.to_numpy(), target, atol=1e-15)

    auto = _book(
        prices=_panel_from_returns(rows),
        forecasts=THREE_FORECASTS,
        shrinkage="auto",
        window=6,
        min_observations=2,
    )
    manual = _book(
        prices=_panel_from_returns(rows),
        forecasts=THREE_FORECASTS,
        shrinkage=1.0,
        window=6,
        min_observations=2,
    )
    assert auto.shrinkage_applied == 1.0
    assert auto.to_dict() == manual.to_dict()


def test_auto_shrinkage_ignores_a_flat_name_and_stays_finite() -> None:
    patterns = {**THREE_PATTERNS, "DDD": [0.0]}
    returns = _panel(patterns).pct_change().dropna()
    covariance = returns.cov()
    expected = _reference_ledoit_wolf(returns.drop(columns=["DDD"]))

    auto = _shrink_covariance(covariance, shrinkage="auto", returns=returns)
    manual = _shrink_covariance(covariance, shrinkage=expected)

    assert np.isfinite(auto.to_numpy()).all()
    assert (auto["DDD"] == 0.0).all()
    assert (auto.loc["DDD"] == 0.0).all()
    pd.testing.assert_frame_equal(auto, manual)


def test_auto_shrinkage_fits_only_moving_names_in_the_aligned_window() -> None:
    # BBB moves early and is flat late; CCC and DDD only exist late, so the
    # aligned window has one flat name (BBB) and three moving ones. The fit
    # must match the reference computed on the moving columns alone.
    dates = pd.bdate_range(end="2026-02-27", periods=81, tz="UTC")
    aaa = [100.0]
    for index in range(80):
        aaa.append(aaa[-1] * (1.0 + A_PATTERN[index % len(A_PATTERN)]))
    bbb = [100.0]
    for index in range(40):
        bbb.append(bbb[-1] * (1.0 + B_PATTERN[index % len(B_PATTERN)]))
    bbb += [bbb[-1]] * 40
    columns: dict[str, list[float | None]] = {"AAA": aaa, "BBB": bbb}
    late = {
        "CCC": [0.005, -0.002, 0.004, -0.001],
        "DDD": [-0.004, 0.003, -0.002, 0.001],
    }
    for symbol, pattern in late.items():
        closes = [50.0]
        series = {}
        for index in range(40, 80):
            closes.append(correct := closes[-1] * (1.0 + pattern[(index - 40) % 4]))
            series[dates[index + 1]] = correct
        columns[symbol] = [series.get(stamp) for stamp in dates]
    prices = pd.DataFrame(columns, index=dates)

    aligned = pd.DataFrame(
        {
            symbol: prices[symbol].dropna().pct_change().dropna().tail(60)
            for symbol in prices.columns
        }
    ).dropna()
    expected = _reference_ledoit_wolf(aligned.drop(columns=["BBB"]))
    report = _book(
        prices=prices,
        forecasts={"AAA": 0.70, "BBB": 0.60, "CCC": 0.65, "DDD": 0.62},
        shrinkage="auto",
        min_observations=30,
    )

    assert expected > 0.0
    assert report.status == "zero_variance"
    assert report.shrinkage_applied == pytest.approx(expected, abs=1e-12)
    assert math.isfinite(report.sigma_p) and report.sigma_p > 0.0
    assert "nan" not in json.dumps(report.to_dict())


def test_auto_shrinkage_is_zero_for_a_single_name_or_identical_correlations() -> None:
    base = pd.Series([0.01, -0.02, 0.015, -0.005, 0.03, -0.01, 0.002, -0.004])
    single = pd.DataFrame({"AAA": base})
    single_cov = single.cov()
    proportional = pd.DataFrame({"AAA": base, "BBB": 2 * base, "CCC": 3 * base})
    proportional_cov = proportional.cov()

    single_result = _shrink_covariance(
        single_cov, shrinkage="auto", returns=single
    )
    proportional_result = _shrink_covariance(
        proportional_cov, shrinkage="auto", returns=proportional
    )

    assert np.isfinite(single_result.to_numpy()).all()
    pd.testing.assert_frame_equal(single_result, single_cov)
    assert np.isfinite(proportional_result.to_numpy()).all()
    pd.testing.assert_frame_equal(proportional_result, proportional_cov)


def test_auto_shrinkage_with_two_moving_names_returns_the_sample_covariance() -> None:
    patterns = {"AAA": A_PATTERN, "BBB": B_PATTERN, "CCC": [0.0]}
    returns = _panel(patterns).pct_change().dropna()
    covariance = returns.cov()

    assert _reference_ledoit_wolf(returns) == 0.0
    shrunk = _shrink_covariance(covariance, shrinkage="auto", returns=returns)
    pd.testing.assert_frame_equal(shrunk, covariance)


def test_auto_shrinkage_directly_refuses_when_the_returns_window_is_missing() -> None:
    covariance = _panel(THREE_PATTERNS).pct_change().dropna().cov()

    with pytest.raises(BudgetInputError, match="needs the aligned returns"):
        _shrink_covariance(covariance, shrinkage="auto")


@pytest.mark.parametrize("shrinkage", ["AUTO", "banana", None, True, [0.5]])
def test_auto_shrinkage_refuses_a_value_that_is_neither_a_number_nor_auto(
    shrinkage,
) -> None:
    with pytest.raises(
        BudgetInputError,
        match=r"shrinkage must be a number in \[0, 1\] or 'auto'",
    ):
        _three_book(shrinkage=shrinkage)


@pytest.mark.parametrize("shrinkage", [-0.1, 1.1, float("nan"), float("inf")])
def test_numeric_shrinkage_outside_the_unit_interval_names_both_options(
    shrinkage: float,
) -> None:
    with pytest.raises(
        BudgetInputError,
        match=r"shrinkage must be in \[0, 1\] or 'auto'",
    ):
        _three_book(shrinkage=shrinkage)
