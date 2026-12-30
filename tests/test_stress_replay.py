"""Historical stress replay: current weights revalued over a past window (#1144)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.portfolio.risk import InsufficientRiskHistory, RiskInputError, historical_stress_replay, replay_digest

AS_OF = datetime(2026, 1, 10, tzinfo=timezone.utc)
BETAS = {"MKT": 0.8, "SMB": 0.25}
PRICES = pd.DataFrame({"AAA": [100.0, 90.0, 82.8, 86.94, 1.0], "BBB": [50.0] * 5},
                      index=pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-20"], utc=True))
FACTORS = pd.DataFrame({"MKT": [0.01, -0.02, 0.005], "SMB": [0.001, 0.002, -0.001]},
                       index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"], utc=True))


def _replay(**overrides) -> dict:
    values = {"prices": PRICES, "weights": {"AAA": 0.5, "BBB": 0.5}, "as_of": AS_OF, "start": "2026-01-02", "end": "2026-01-07"}
    values.update(overrides)
    return historical_stress_replay(**values)


def test_hand_computed_three_day_two_asset_replay() -> None:
    report = _replay()
    assert report["symbols"] == ["AAA", "BBB"] and report["window_observations"] == 3
    assert [d["date"] for d in report["days"]] == ["2026-01-05", "2026-01-06", "2026-01-07"]
    for key, want in (("portfolio_return", [-0.05, -0.04, 0.025]), ("portfolio_loss", [0.05, 0.04, -0.025]), ("cumulative_loss", [0.05, 0.088, 0.0652])):
        assert [d[key] for d in report["days"]] == pytest.approx(want, abs=1e-12)
    assert report["cumulative_loss"] == pytest.approx(0.0652, abs=1e-12)
    assert report["worst_day"] == "2026-01-05" and report["worst_day_loss"] == pytest.approx(0.05, abs=1e-12)
    assert report["worst_day_return"] == pytest.approx(-0.05, abs=1e-12) and report["factor_attribution"] is None


def test_as_of_cutoff_and_fail_closed() -> None:
    cut = datetime(2026, 1, 7, tzinfo=timezone.utc)
    extra = pd.DataFrame({"AAA": [1.0], "BBB": [1.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-01-07 12:00", tz="UTC")]))
    assert _replay(prices=pd.concat([PRICES, extra]), as_of=cut) == _replay(as_of=cut)
    cases = [({"as_of": datetime(2026, 1, 10)}, RiskInputError, "timezone-aware"), ({"as_of": "not-a-date"}, RiskInputError, "not-a-date"),
             ({"end": "2026-01-08", "as_of": cut}, RiskInputError, "2026-01-08"), ({"start": "2025-12-01", "end": "2025-12-31"}, InsufficientRiskHistory, "2025-12-01"),
             ({"start": "2026-01-06", "end": "2026-01-07"}, InsufficientRiskHistory, "1")]
    for overrides, error, needle in cases:
        with pytest.raises(error) as excinfo:
            _replay(**overrides)
        assert needle in str(excinfo.value)
    panel = PRICES.copy()
    panel.loc[pd.Timestamp("2026-01-06", tz="UTC"), "AAA"] = float("nan")
    with pytest.raises(RiskInputError) as excinfo:
        _replay(prices=panel)
    assert "AAA" in str(excinfo.value) and "2026-01-06" in str(excinfo.value)
    with pytest.raises(RiskInputError, match="ZZZ"):
        _replay(weights={"AAA": 0.5, "ZZZ": 0.5})
    for weights in ({"AAA": 0.7, "BBB": 0.7}, {"AAA": -0.1}):
        with pytest.raises(RiskInputError):
            _replay(weights=weights)


def test_factor_propagation_sums_to_total_and_fails_closed() -> None:
    report = _replay(factor_returns=FACTORS, factor_betas={"SMB": 0.25, "MKT": 0.8})
    attribution = report["factor_attribution"]
    assert [item["factor"] for item in attribution["factors"]] == ["MKT", "SMB"]
    expected = {"2026-01-05": (-0.05, [0.8 * 0.01, 0.25 * 0.001]), "2026-01-06": (-0.04, [0.8 * -0.02, 0.25 * 0.002]), "2026-01-07": (0.025, [0.8 * 0.005, 0.25 * -0.001])}
    for day in report["days"]:
        total, want = expected[day["date"]]
        got = [item["contribution"] for item in day["factor_contributions"]]
        assert got == pytest.approx(want, abs=1e-12) and day["residual"] == pytest.approx(total - sum(want), abs=1e-12)
        assert sum(got) + day["residual"] == pytest.approx(total, abs=1e-12)
    assert attribution["residual_total"] == pytest.approx(sum(d["residual"] for d in report["days"]), abs=1e-12)
    total = sum(d["portfolio_return"] for d in report["days"])
    assert sum(f["total_contribution"] for f in attribution["factors"]) + attribution["residual_total"] == pytest.approx(total, abs=1e-12)
    with pytest.raises(RiskInputError, match="2026-01-06"):
        _replay(factor_returns=FACTORS.drop(index=pd.Timestamp("2026-01-06", tz="UTC")), factor_betas=BETAS)
    for overrides in ({"factor_returns": FACTORS, "factor_betas": {"MKT": 0.8}}, {"factor_returns": FACTORS}, {"factor_betas": BETAS}):
        with pytest.raises(RiskInputError):
            _replay(**overrides)


def test_replay_hash_is_canonical_and_order_independent() -> None:
    report = _replay()
    body = {key: value for key, value in report.items() if key != "replay_hash"}
    expected = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    assert report["replay_hash"] == expected == replay_digest(report) == _replay()["replay_hash"]
    plain = _replay(factor_returns=FACTORS, factor_betas=BETAS)
    shuffled = _replay(prices=PRICES.iloc[::-1], weights={"BBB": 0.5, "AAA": 0.5}, factor_returns=FACTORS.iloc[::-1], factor_betas={"SMB": 0.25, "MKT": 0.8})
    assert json.dumps(shuffled, sort_keys=True) == json.dumps(plain, sort_keys=True)


def _write_cli_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    panel = PRICES.loc[:"2026-01-07"]
    rows = ["date,symbol,close"] + [f"{stamp.date().isoformat()},{symbol},{row[symbol]:.6f}" for stamp, row in panel.iterrows() for symbol in ("AAA", "BBB")]
    prices, weights, factors = tmp_path / "prices.csv", tmp_path / "weights.json", tmp_path / "factors.json"
    prices.write_text("\n".join(rows) + "\n", encoding="utf-8")
    weights.write_text(json.dumps({"AAA": 0.5, "BBB": 0.5}), encoding="utf-8")
    factors.write_text(json.dumps({"MKT": {"beta": 0.8, "returns": {"2026-01-05": 0.01, "2026-01-06": -0.02, "2026-01-07": 0.005}},
                                   "SMB": {"beta": 0.25, "returns": {"2026-01-05": 0.001, "2026-01-06": 0.002, "2026-01-07": -0.001}}}), encoding="utf-8")
    return prices, weights, factors


def test_cli_json_text_exit_codes_and_hash_seed_identity(tmp_path: Path) -> None:
    prices, weights, factor_file = _write_cli_inputs(tmp_path)
    args = ["portfolio", "stress-replay", "--prices", str(prices), "--weights", str(weights), "--as-of", "2026-01-10T00:00:00+00:00", "--start", "2026-01-02", "--end", "2026-01-07"]
    runner = CliRunner()
    result = runner.invoke(app, args + ["--factors", str(factor_file), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["window_observations"] == 3 and payload["replay_hash"] == replay_digest(payload)
    assert payload["provenance"]["as_of"] == "2026-01-10T00:00:00+00:00" and payload["provenance"]["prices_file"].endswith("prices.csv")
    assert payload["factor_attribution"] is not None and not list(tmp_path.glob("*.db"))
    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    for needle in ("2026-01-02..2026-01-07", "observations=3", "cumulative_loss=0.065200", "worst_day=2026-01-05", "replay_hash "):
        assert needle in text.output
    assert payload["replay_hash"] in runner.invoke(app, args + ["--factors", str(factor_file), "--json"]).output
    for extra, code, needle in ((["--end", "2026-01-11"], 2, "2026-01-11"), (["--as-of", "2026-01-10T00:00:00"], 2, "--as-of"),
                                (["--start", "2026-01-06"], 3, "1 return observation"), (["--start", "2025-12-01", "--end", "2025-12-31"], 3, "no bars")):
        failed = runner.invoke(app, args + extra)
        assert failed.exit_code == code, failed.output
        assert needle in re.sub(r"\x1b\[[0-9;]*m", "", failed.output)
    command = [sys.executable, "-c", "from janus.cli import app; app()"] + args + ["--factors", str(factor_file), "--json"]
    outputs = []
    for seed in ("0", "12345"):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "core") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONHASHSEED"] = seed
        completed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1]
