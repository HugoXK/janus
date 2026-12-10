"""Point-in-time FX rates (#801).

The contract is narrow on purpose: a rate is visible only at or after the
instant it was published, a direct observation beats a derived inverse, and a
missing pair is a typed refusal rather than a silent 1.0.
"""

from __future__ import annotations

import math

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.fx import FxError, FxRateStore
from janus.memory.store import open_store

RUNNER = CliRunner()
EARLY = "2026-01-01T00:00:00+00:00"
MID = "2026-01-02T00:00:00+00:00"
LATE = "2026-01-03T00:00:00+00:00"


@pytest.fixture()
def store(tmp_path):
    opened = open_store(tmp_path / "janus.db")
    try:
        yield opened
    finally:
        opened.close()


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "janus.db"
    opened = open_store(path)
    opened.close()
    return path


def test_rate_is_point_in_time(store) -> None:
    fx = FxRateStore(store)
    fx.record("USD", "HKD", EARLY, 7.75, source="manual")
    fx.record("USD", "HKD", LATE, 7.85, source="manual")

    at_mid, derived = fx.rate("USD", "HKD", "2026-01-02T00:00:00+00:00")

    assert derived == "direct"
    assert at_mid.rate == 7.75
    assert at_mid.as_of.isoformat() == EARLY
    assert fx.rate("USD", "HKD", LATE)[0].rate == 7.85

    with pytest.raises(FxError) as caught:
        fx.rate("USD", "HKD", "2025-12-31T00:00:00+00:00")
    assert caught.value.code == "fx_rate_missing"
    assert "USD/HKD" in caught.value.detail
    assert "2025-12-31" in caught.value.detail


def test_inverse_pair_is_derived_not_stored(store) -> None:
    fx = FxRateStore(store)
    fx.record("USD", "HKD", EARLY, 7.80)

    rate, derived = fx.rate("HKD", "USD", MID)

    assert derived == "inverse"
    assert rate.base == "HKD" and rate.quote == "USD"
    assert math.isclose(rate.rate, 1.0 / 7.80, rel_tol=1e-12)
    assert rate.as_of.isoformat() == EARLY
    assert fx.history("HKD", "USD") == []


def test_conflicting_rate_is_refused(store) -> None:
    fx = FxRateStore(store)
    first = fx.record("USD", "HKD", EARLY, 7.80)

    again = fx.record("USD", "HKD", EARLY, 7.80)
    assert again.rate == first.rate
    assert again.recorded_at == first.recorded_at

    with pytest.raises(FxError) as caught:
        fx.record("USD", "HKD", EARLY, 7.81)
    assert caught.value.code == "fx_rate_conflict"
    assert "7.8" in caught.value.detail
    assert fx.history("USD", "HKD")[0].rate == 7.80


def test_convert_and_cli_json(store, db) -> None:
    FxRateStore(store).record("USD", "HKD", EARLY, 7.80)

    converted = FxRateStore(store).convert(1000, "USD", "HKD", MID)
    assert converted["converted"] == pytest.approx(7800.0)
    assert converted["derived"] == "direct"
    assert converted["as_of"] == MID
    assert converted["rate_as_of"] == EARLY

    result = RUNNER.invoke(
        app,
        [
            "fx",
            "rate",
            "--base",
            "USD",
            "--quote",
            "HKD",
            "--as-of",
            MID,
            "--amount",
            "1000",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert '"converted": 7800.0' in result.output
    assert f'"as_of": "{MID}"' in result.output

    import json

    payload = json.loads(result.output)
    assert payload["rate"] == converted["rate"]
    assert payload["derived"] == converted["derived"]


def test_cli_missing_pair_is_a_typed_error(db) -> None:
    result = RUNNER.invoke(
        app,
        ["fx", "rate", "--base", "USD", "--quote", "JPY", "--as-of", MID, "--db", str(db)],
    )

    assert result.exit_code == 2
    assert "fx_rate_missing" in result.output
    assert "USD/JPY" in result.output
    assert "Traceback" not in result.output


def test_codes_and_rate_are_validated(store) -> None:
    fx = FxRateStore(store)
    cases = [
        ("usd", "HKD", EARLY, 7.8, "fx_code_invalid"),
        ("USD", "HKD", EARLY, 0.0, "fx_rate_invalid"),
        ("USD", "HKD", EARLY, -1.0, "fx_rate_invalid"),
        ("USD", "HKD", EARLY, float("inf"), "fx_rate_invalid"),
        ("USD", "HKD", EARLY, float("nan"), "fx_rate_invalid"),
        ("USD", "USD", EARLY, 1.0, "fx_pair_invalid"),
        ("USD", "HKD", "2026-01-01", 7.8, "fx_timestamp_invalid"),
    ]
    for base, quote, as_of, rate, code in cases:
        with pytest.raises(FxError) as caught:
            fx.record(base, quote, as_of, rate)
        assert caught.value.code == code, (base, quote, as_of, rate)
    assert fx.history("USD", "HKD") == []


def test_history_is_bounded_and_newest_first(store) -> None:
    fx = FxRateStore(store)
    fx.record("USD", "HKD", EARLY, 7.75)
    fx.record("USD", "HKD", MID, 7.80)
    fx.record("USD", "HKD", LATE, 7.85)

    rows = fx.history("USD", "HKD", limit=2)
    assert [row.as_of.isoformat() for row in rows] == [LATE, MID]

    before = fx.history("USD", "HKD", before=MID)
    assert [row.as_of.isoformat() for row in before] == [MID, EARLY]

    with pytest.raises(FxError) as caught:
        fx.history("USD", "HKD", limit=0)
    assert caught.value.code == "fx_limit_invalid"
