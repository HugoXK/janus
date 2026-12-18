"""Real-data walk-forward report tests (#730).

The committed fixture is synthetic and must stay byte-for-byte reproducible; it
is the one-command proof that a clean checkout can produce the report without
licensed market data. Operator paths are exercised with temporary panels and
packs, and every refusal is checked for a named error and exit code 2.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from janus.eval.real_pack import build_walk_forward_pack, panel_sha256, write_pack
from janus.eval.real_report import (
    ARMS,
    DISCLAIMER,
    RealReportError,
    build_report,
    load_price_panel,
    load_report_pack,
    load_sectors,
    render_json,
    render_markdown,
    leakage_fuzz_summary,
)
from janus.forecast.calibration import log_loss

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "real_report.py"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "real_report"
PRICES = FIXTURE_DIR / "prices.csv"
HOLDOUT_PRICES = FIXTURE_DIR / "holdout_prices.csv"
SECTORS = FIXTURE_DIR / "sectors.csv"
EXPECTED = FIXTURE_DIR / "expected.json"
COMMITTED_HOLDOUT = REPO_ROOT / "core" / "janus" / "eval" / "packs" / "beliefbench_holdout.json"
COMMITTED_HOLDOUT_SHA = REPO_ROOT / "core" / "janus" / "eval" / "packs" / "HOLDOUT.sha256"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("real_report_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def small_report(
    panel: pd.DataFrame | None = None,
    *,
    holdout_panel: pd.DataFrame | None = None,
    costs_bps: float = 10.0,
    bootstrap: int = 25,
    require_clean: bool = True,
) -> dict:
    dev = panel if panel is not None else load_price_panel(PRICES)
    return build_report(
        dev,
        pack_id="fixture-real-report",
        horizons=("1D", "1W", "1M"),
        version="1.0.0",
        fold_every=12,
        sectors=load_sectors(SECTORS),
        costs_bps=costs_bps,
        bootstrap=bootstrap,
        seed=7,
        min_train_rows=10,
        require_clean=require_clean,
        provenance="synthetic-fixture",
        holdout_panel=holdout_panel,
    )


def call_main(
    module: ModuleType,
    args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    capsys.readouterr()
    code = module.main(args)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def assert_named_error(stdout: str, stderr: str, code_name: str) -> None:
    assert stdout == ""
    assert f"error [{code_name}]:" in stderr
    assert "Traceback" not in stderr


# ---------------------------------------------------------------------------
# Fixture and determinism


def test_fixture_matches_committed_expectation_and_shape() -> None:
    script = load_script()
    report = script.build_fixture_report()

    assert render_json(report) == EXPECTED.read_text(encoding="utf-8")
    assert report["provenance"] == "synthetic-fixture"
    assert report["provenance_detail"]["not_market_data"] is True
    assert "not market data" in report["provenance_detail"]["label"].lower()
    assert report["config"]["arms"] == list(ARMS)
    assert set(report["arms"]) == set(ARMS)

    dev_folds = report["folds"]
    skipped = [fold for fold in dev_folds if fold["skipped"]]
    evaluated = [fold for fold in dev_folds if not fold["skipped"]]
    assert len(dev_folds) == 5
    assert len(skipped) == 2
    assert all(fold["reason"] == "insufficient_training_rows" for fold in skipped)
    assert all(fold["forecasts"] == {} and fold["arms"] == {} for fold in skipped)
    assert len(evaluated) == 3
    assert report["sample_limits"]["skipped_folds"]
    assert len(report["sample_limits"]["skipped_folds"]) == 2
    # Skipped folds are excluded from aggregates: only evaluated test rows count.
    evaluated_rows = sum(fold["test_rows"] for fold in evaluated)
    for arm in ARMS:
        assert report["arms"][arm]["n"] == evaluated_rows
        assert report["arms"][arm]["fold_count"] == len(evaluated)

    holdout = report["holdout"]
    assert holdout is not None
    assert holdout["provenance"] == "synthetic-fixture"
    assert holdout["sample_limits"]["training_rows_source"] == "dev-pack"
    assert all(not fold["skipped"] for fold in holdout["folds"])
    assert holdout["sample_limits"]["contamination_hits"] == []
    # Holdout scenario counts are disjoint from the dev pack.
    dev_ids = {
        scenario_id
        for fold in dev_folds
        for scenario_id in fold["scenario_ids"]
    }
    holdout_ids = {
        scenario_id
        for fold in holdout["folds"]
        for scenario_id in fold["scenario_ids"]
    }
    assert dev_ids and holdout_ids and dev_ids.isdisjoint(holdout_ids)
    # Sample limits travel with the numbers.
    limits = report["sample_limits"]
    assert limits["horizons"] == {"1D": 15, "1M": 15, "1W": 15}
    assert limits["regimes"]
    assert limits["symbols"] == ["AAA", "BBB", "CCC"]
    assert limits["bootstrap"] == 500
    assert limits["seed"] == 7
    assert limits["costs_bps"] == 10.0
    assert limits["leakage_fuzz"]["ok"] is True
    assert all(limits["leakage_fuzz"]["attacks"].values())


def test_fixture_cli_prints_exact_json_and_check_passes() -> None:
    result = run_script("--fixture", "--json")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout.encode("utf-8") == EXPECTED.read_bytes()

    checked = run_script("--fixture", "--check")
    assert checked.returncode == 0, checked.stderr
    assert "expected.json" in checked.stdout


def test_fixture_check_drift_is_named_and_exit_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = load_script()
    tampered = tmp_path / "expected.json"
    body = EXPECTED.read_text(encoding="utf-8")
    tampered.write_text(body.replace('"costs_bps": 10.0', '"costs_bps": 11.0', 1), encoding="utf-8")
    monkeypatch.setattr(script, "FIXTURE_EXPECTED", tampered)

    code = script.main(["--fixture", "--check"])

    captured = capsys.readouterr()
    assert code == 1
    assert "error [drift]:" in captured.err
    assert "Traceback" not in captured.err


def test_report_is_byte_deterministic_and_disclaims_advice() -> None:
    script = load_script()
    first = script.build_fixture_report()
    second = script.build_fixture_report()

    assert render_json(first) == render_json(second)
    assert render_markdown(first) == render_markdown(second)

    markdown = render_markdown(first)
    assert DISCLAIMER in markdown
    assert "no orders are executed" in markdown.lower()
    assert "not investment advice" in markdown.lower()
    lowered = markdown.lower()
    for forbidden in ("guarantee", "guaranteed", "risk-free", "promise"):
        assert forbidden not in lowered
    assert "holdout" in lowered
    assert "skipped" in lowered
    assert "insufficient_training_rows" in markdown
    assert "independence" not in lowered  # no invented statistical claims


# ---------------------------------------------------------------------------
# Walk-forward isolation


def test_appending_or_truncating_future_rows_does_not_change_earlier_folds() -> None:
    panel = load_price_panel(PRICES)
    baseline = small_report(panel)

    truncated = small_report(panel.iloc[:100].copy())
    truncated_built = build_walk_forward_pack(
        panel.iloc[:100].copy(),
        pack_id="truncated-v1",
        horizons=("1D", "1W", "1M"),
        fold_every=12,
        sectors=load_sectors(SECTORS),
    )
    last_session = panel.index[99]
    for scenario in truncated_built.to_dict()["scenarios"]:
        assert pd.Timestamp(scenario["resolved_at"]) <= last_session
    future_dates = pd.bdate_range("2024-06-17", periods=20, tz="UTC")
    future = pd.DataFrame(
        {"AAA": 101.0, "BBB": 82.0, "CCC": 63.0}, index=future_dates
    )
    extended = small_report(pd.concat([panel, future]))

    baseline_folds = {fold["as_of"]: fold for fold in baseline["folds"]}
    truncated_folds = {fold["as_of"]: fold for fold in truncated["folds"]}
    extended_folds = {fold["as_of"]: fold for fold in extended["folds"]}
    shared = sorted(set(truncated_folds) & set(baseline_folds))
    assert len(shared) == 3
    for as_of in shared:
        assert truncated_folds[as_of] == baseline_folds[as_of]
    for as_of, fold in baseline_folds.items():
        assert extended_folds[as_of] == fold
    # The skipped folds at the start stay skipped for the same reason.
    assert baseline["folds"][0]["skipped"] is True
    assert baseline["folds"][0]["reason"] == "insufficient_training_rows"
    assert baseline["folds"][0]["train_rows"] == 0


def test_shuffled_panel_rows_produce_the_same_report(tmp_path: Path) -> None:
    frame = pd.read_csv(PRICES)
    shuffled = frame.sample(frac=1.0, random_state=17).reset_index(drop=True)
    shuffled_path = tmp_path / "shuffled.csv"
    shuffled.to_csv(shuffled_path, index=False)

    original = small_report(load_price_panel(PRICES))
    permuted = small_report(load_price_panel(shuffled_path))
    assert render_json(permuted) == render_json(original)


def test_a_holdout_panel_never_changes_dev_or_training_rows() -> None:
    dev = load_price_panel(PRICES)
    holdout = load_price_panel(HOLDOUT_PRICES)
    dev_only = small_report(dev)
    with_holdout = small_report(dev, holdout_panel=holdout)

    assert with_holdout["folds"] == dev_only["folds"]
    assert with_holdout["arms"] == dev_only["arms"]
    assert with_holdout["provenance_detail"] == dev_only["provenance_detail"]
    assert with_holdout["sample_limits"] == dev_only["sample_limits"]

    mutated = holdout.copy()
    mutated["AAA"] = mutated["AAA"] * 1.7 + 15.0
    changed_holdout = small_report(dev, holdout_panel=mutated)
    assert changed_holdout["folds"] == dev_only["folds"]
    assert changed_holdout["arms"] == dev_only["arms"]
    assert changed_holdout["holdout"]["arms"] != with_holdout["holdout"]["arms"]
    # Dev pack has 45 scenarios, all resolved before the first holdout fold.
    assert all(fold["train_rows"] == 45 for fold in with_holdout["holdout"]["folds"])


# ---------------------------------------------------------------------------
# Pack refusals, holdout digest, panel hash and contamination


def test_external_pack_is_refused_and_allowed_when_explicit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = load_script()
    panel = load_price_panel(PRICES)
    built = build_walk_forward_pack(
        panel,
        pack_id="external-v1",
        horizons=("1D",),
        fold_every=12,
    )
    pack_path = write_pack(tmp_path / "external.json", built)
    out = tmp_path / "report.md"
    json_path = tmp_path / "report.json"
    base = [
        "--pack",
        str(pack_path),
        "--pack-id",
        "external-v1",
        "--prices",
        str(PRICES),
        "--out",
        str(out),
        "--json",
        str(json_path),
        "--horizon",
        "1D",
        "--min-train-rows",
        "3",
        "--bootstrap",
        "5",
    ]
    code, stdout, stderr = call_main(script, base, capsys)
    assert code == 2
    assert_named_error(stdout, stderr, "external_pack_refused")
    assert not out.exists() and not json_path.exists()

    # Explicit allow + matching panel succeeds; report carries operator provenance.
    code, _stdout, stderr = call_main(script, base + ["--allow-external"], capsys)
    assert code == 0, stderr
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["provenance"] == "operator-panel"
    assert payload["provenance_detail"]["not_market_data"] is False

    # A different panel fails the provenance hash check by name.
    wrong_panel = tmp_path / "wrong.csv"
    pd.DataFrame(
        [
            {
                "date": stamp.date().isoformat(),
                "symbol": symbol,
                "close": float(value),
            }
            for stamp, row in load_price_panel(HOLDOUT_PRICES).iterrows()
            for symbol, value in row.items()
        ]
    ).to_csv(wrong_panel, index=False)
    code, stdout, stderr = call_main(
        script,
        [arg if arg != str(PRICES) else str(wrong_panel) for arg in base] + ["--allow-external"],
        capsys,
    )
    assert code == 2
    assert_named_error(stdout, stderr, "panel_sha256_mismatch")


def test_holdout_pack_requires_explicit_flag_and_matching_digest(
    tmp_path: Path,
) -> None:
    copied = tmp_path / "beliefbench_holdout.json"
    copied.write_text(COMMITTED_HOLDOUT.read_text(encoding="utf-8"), encoding="utf-8")

    # A holdout split is refused unless explicitly allowed.
    with pytest.raises(RealReportError) as excinfo:
        load_report_pack(copied)
    assert excinfo.value.code == "holdout_refused"

    # In-repo holdout needs the pinned digest beside it.
    with pytest.raises(RealReportError) as excinfo:
        load_report_pack(copied, allow_holdout=True)
    assert excinfo.value.code == "holdout_refused"
    assert "HOLDOUT.sha256" in excinfo.value.detail or "holdout" in excinfo.value.detail.lower()

    (tmp_path / "HOLDOUT.sha256").write_text(
        COMMITTED_HOLDOUT_SHA.read_text(encoding="utf-8"), encoding="utf-8"
    )
    payload = load_report_pack(copied, allow_holdout=True)
    assert payload["split"] == "holdout"

    # Tampering with the pack breaks the digest check before anything runs.
    tampered = json.loads(copied.read_text(encoding="utf-8"))
    tampered["pack_id"] = "tampered"
    copied.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    with pytest.raises(RealReportError) as excinfo:
        load_report_pack(copied, allow_holdout=True)
    assert excinfo.value.code == "holdout_refused"


def test_holdout_pack_is_refused_as_the_dev_pack(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = load_script()
    pack_dir = tmp_path / "packs"
    pack_dir.mkdir()
    for source in (COMMITTED_HOLDOUT, COMMITTED_HOLDOUT_SHA):
        (pack_dir / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    code, stdout, stderr = call_main(
        script,
        [
            "--pack",
            str(pack_dir / COMMITTED_HOLDOUT.name),
            "--prices",
            str(PRICES),
            "--pack-id",
            "x",
            "--out",
            str(tmp_path / "r.md"),
            "--json",
            str(tmp_path / "r.json"),
            "--allow-holdout",
        ],
        capsys,
    )
    assert code == 2
    assert_named_error(stdout, stderr, "holdout_refused")


@pytest.mark.parametrize(
    ("tamper", "condition"),
    [
        ("post-as-of", "post-as-of-import"),
        ("answer-in-evidence", "answer-in-evidence"),
        ("answer-in-question", "answer-in-question"),
    ],
)
def test_require_clean_names_the_contamination_condition(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    tamper: str,
    condition: str,
) -> None:
    script = load_script()
    panel = load_price_panel(PRICES)
    built = build_walk_forward_pack(
        panel,
        pack_id="contaminated-v1",
        horizons=("1D",),
        fold_every=12,
    )
    payload = built.to_dict()
    scenario = next(row for row in payload["scenarios"] if row["resolution"]["outcome"] == 1)
    if tamper == "post-as-of":
        scenario["evidence"][0]["observed_at"] = scenario["resolved_at"]
    elif tamper == "answer-in-evidence":
        scenario["evidence"][0]["text"] += " (up)"
    else:
        scenario["question"] = "Will it go up?"
    pack_path = tmp_path / "contaminated.json"
    pack_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    out = tmp_path / "report.md"
    json_path = tmp_path / "report.json"
    code, stdout, stderr = call_main(
        script,
        [
            "--pack",
            str(pack_path),
            "--prices",
            str(PRICES),
            "--pack-id",
            "contaminated-v1",
            "--out",
            str(out),
            "--json",
            str(json_path),
            "--allow-external",
            "--require-clean",
            "--horizon",
            "1D",
            "--min-train-rows",
            "3",
            "--bootstrap",
            "1",
        ],
        capsys,
    )
    assert code == 2
    assert_named_error(stdout, stderr, "contamination")
    assert condition in stderr
    assert not out.exists() and not json_path.exists()


def test_leakage_fuzz_is_green_for_both_panels() -> None:
    for panel_path in (PRICES, HOLDOUT_PRICES):
        summary = leakage_fuzz_summary(load_price_panel(panel_path))
        assert summary["ok"] is True
        assert summary["attacks"] == {
            "future-row": True,
            "restatement": True,
            "restatement-forward": True,
            "duplicate-identical": True,
            "duplicate-conflict": True,
            "shuffled-time": True,
        }
        assert summary["digest"]


# ---------------------------------------------------------------------------
# Input validation matrix


def _valid_long_panel(symbols: tuple[str, ...] = ("AAA", "BBB"), sessions: int = 70) -> list[dict]:
    dates = pd.bdate_range("2024-01-01", periods=sessions)
    rows = []
    for index, date in enumerate(dates):
        for number, symbol in enumerate(symbols):
            rows.append(
                {
                    "date": date.strftime("%Y-%m-%d"),
                    "symbol": symbol,
                    "close": 100.0 + number * 10.0 + index * 0.1 + (index % 7) * 0.2,
                }
            )
    return rows


def _write_rows(path: Path, rows: list[dict]) -> Path:
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("missing_column", "invalid_panel"),
        ("missing_cell", "invalid_panel"),
        ("duplicate_row", "invalid_panel"),
        ("non_finite", "invalid_panel"),
        ("malformed_date", "invalid_panel"),
        ("empty_file", "invalid_panel"),
        ("short_history", "short_history"),
        ("unknown_horizon", "unknown_horizon"),
        ("negative_costs", "invalid_costs_bps"),
        ("nan_costs", "invalid_costs_bps"),
        ("zero_bootstrap", "invalid_bootstrap"),
        ("zero_min_train", "invalid_min_train_rows"),
        ("bad_fold_every", "invalid_fold_every"),
        ("bad_sectors", "invalid_sectors"),
        ("missing_outputs", "invalid_arguments"),
    ],
)
def test_input_errors_are_named_exit_two_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    expected_code: str,
) -> None:
    script = load_script()
    prices = _write_rows(tmp_path / "prices.csv", _valid_long_panel())
    sectors: Path | None = None
    extra: list[str] = []
    if case == "missing_column":
        frame = pd.read_csv(prices).drop(columns=["close"])
        frame.to_csv(prices, index=False)
    elif case == "missing_cell":
        rows = _valid_long_panel()
        rows = [row for row in rows if not (row["symbol"] == "BBB" and row["date"] == rows[10]["date"])]
        _write_rows(prices, rows)
    elif case == "duplicate_row":
        rows = _valid_long_panel()
        rows.append(dict(rows[0]))
        _write_rows(prices, rows)
    elif case == "non_finite":
        rows = _valid_long_panel()
        rows[0]["close"] = "nan"
        _write_rows(prices, rows)
    elif case == "malformed_date":
        rows = _valid_long_panel()
        rows[0]["date"] = "not-a-date"
        _write_rows(prices, rows)
    elif case == "empty_file":
        prices.write_text("", encoding="utf-8")
    elif case == "short_history":
        _write_rows(prices, _valid_long_panel(symbols=("AAA",), sessions=30))
    elif case == "unknown_horizon":
        extra = ["--horizon", "2D"]
    elif case == "negative_costs":
        extra = ["--costs-bps", "-1"]
    elif case == "nan_costs":
        extra = ["--costs-bps", "nan"]
    elif case == "zero_bootstrap":
        extra = ["--bootstrap", "0"]
    elif case == "zero_min_train":
        extra = ["--min-train-rows", "0"]
    elif case == "bad_fold_every":
        extra = ["--fold-every", "0"]
    elif case == "bad_sectors":
        sectors = tmp_path / "sectors.csv"
        sectors.write_text("symbol\nAAA\n", encoding="utf-8")
    out = tmp_path / "report.md"
    json_path = tmp_path / "report.json"
    args = [
        "--prices",
        str(prices),
        "--pack-id",
        "validation-v1",
        "--horizon",
        "1D",
        *extra,
    ]
    if sectors is not None:
        args += ["--sectors", str(sectors)]
    if case != "missing_outputs":
        args += ["--out", str(out), "--json", str(json_path)]
    code, stdout, stderr = call_main(script, args, capsys)
    assert code == 2
    assert_named_error(stdout, stderr, expected_code)
    assert not out.exists() and not json_path.exists()


# ---------------------------------------------------------------------------
# Metrics, costs, skipped folds and operator holdout path


def test_always_up_and_always_down_metrics_are_exact() -> None:
    report = small_report()
    outcomes: dict[str, float] = {}
    built = build_walk_forward_pack(
        load_price_panel(PRICES),
        pack_id="fixture-real-report",
        horizons=("1D", "1W", "1M"),
        fold_every=12,
        sectors=load_sectors(SECTORS),
    )
    for scenario in built.to_dict()["scenarios"]:
        outcomes[scenario["id"]] = float(scenario["resolution"]["outcome"])
    evaluated_ids = [
        scenario_id
        for fold in report["folds"]
        if not fold["skipped"]
        for scenario_id in fold["scenario_ids"]
    ]
    y = [outcomes[scenario_id] for scenario_id in evaluated_ids]
    n = len(y)
    up_rate = sum(y) / n
    down_rate = 1.0 - up_rate

    up = report["arms"]["always_up"]
    down = report["arms"]["always_down"]
    assert up["n"] == n and down["n"] == n
    assert up["brier"] == round(down_rate, 6)
    assert down["brier"] == round(up_rate, 6)
    assert up["directional_accuracy"] == round(up_rate, 6)
    assert down["directional_accuracy"] == round(down_rate, 6)
    assert up["ece"] == round(down_rate, 6)
    assert down["ece"] == round(up_rate, 6)
    eps = 1e-12
    assert up["log_loss"] == round(log_loss([1.0] * n, y, eps=eps), 6)
    assert down["log_loss"] == round(log_loss([0.0] * n, y, eps=eps), 6)
    assert up["citation_coverage"] == 1.0
    # Always-up is the mirror of always-down on Brier.
    assert abs(up["brier"] + down["brier"] - 1.0) < 1e-9


def test_costs_turnover_and_skipped_fold_aggregation() -> None:
    free = small_report(costs_bps=0.0)
    costly = small_report(costs_bps=25.0)
    for arm in ARMS:
        free_arm = free["arms"][arm]
        costly_arm = costly["arms"][arm]
        assert free_arm["costs_bps"] == 0.0
        assert costly_arm["costs_bps"] == 25.0
        assert free_arm["net_return"] == free_arm["gross_return"]
        expected_net = round(
            costly_arm["gross_return"] - costly_arm["turnover"] * 25.0 / 10000.0,
            6,
        )
        assert abs(costly_arm["net_return"] - expected_net) <= 1e-6
        assert costly_arm["turnover"] > 0.0
        assert costly_arm["net_return"] < costly_arm["gross_return"]
    # Every skipped fold is listed and excluded from aggregate sample size.
    for report in (free, costly):
        evaluated_rows = sum(
            fold["test_rows"] for fold in report["folds"] if not fold["skipped"]
        )
        assert report["arms"]["logistic"]["n"] == evaluated_rows
        skipped_as_of = {
            fold["as_of"] for fold in report["folds"] if fold["skipped"]
        }
        assert skipped_as_of == {
            entry["as_of"] for entry in report["sample_limits"]["skipped_folds"]
        }
        for fold in report["folds"]:
            if fold["skipped"]:
                assert fold["forecasts"] == {}
                assert fold["arms"] == {}


def test_operator_holdout_path_writes_both_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = load_script()
    out = tmp_path / "report.md"
    json_path = tmp_path / "report.json"
    code = script.main(
        [
            "--prices",
            str(PRICES),
            "--sectors",
            str(SECTORS),
            "--holdout-prices",
            str(HOLDOUT_PRICES),
            "--pack-id",
            "operator-v1",
            "--out",
            str(out),
            "--json",
            str(json_path),
            "--horizon",
            "1D",
            "--horizon",
            "1W",
            "--horizon",
            "1M",
            "--fold-every",
            "12",
            "--min-train-rows",
            "10",
            "--bootstrap",
            "10",
            "--seed",
            "7",
            "--costs-bps",
            "10",
            "--require-clean",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert out.exists() and json_path.exists()
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["provenance"] == "operator-panel"
    assert payload["provenance_detail"]["not_market_data"] is False
    assert payload["provenance_detail"]["panel_sha256"] == panel_sha256(
        load_price_panel(PRICES)
    )
    assert payload["holdout"] is not None
    assert payload["holdout"]["sample_limits"]["training_rows_source"] == "dev-pack"
    markdown = out.read_text(encoding="utf-8")
    assert "Holdout" in markdown
    assert "not investment advice" in markdown.lower()
    assert "no orders are executed" in markdown.lower()
