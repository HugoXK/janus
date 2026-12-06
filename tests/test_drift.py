from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.drift import (
    DriftDataError,
    DriftInputError,
    DriftPolicyError,
    FeatureSlo,
    MetricResult,
    SloReport,
    coverage,
    drift_hash,
    evaluate,
    freshness_hours,
    ks,
    load_policy,
    load_rows_csv,
    psi,
    psi_bin_counts,
)
from janus.cli import app

runner = CliRunner()
FIXTURES = Path(__file__).parent / "fixtures" / "drift"
ROWS = FIXTURES / "rows.csv"
POLICY = FIXTURES / "policy.json"
AS_OF = "2026-02-10T00:00:00Z"
CLOCK = datetime(2026, 2, 10, tzinfo=timezone.utc)
BASELINE = "2026-01-10T00:00:00Z"
RSI_CURRENT = "2026-02-09T18:00:00Z"
ATR_CURRENT = "2026-02-09T12:00:00Z"


def _run(*args: str):
    return runner.invoke(app, ["features", "slo", *args])


def _read_rows() -> list[dict[str, str]]:
    with ROWS.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _write_rows(path: Path, rows: list[dict[str, str]]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["feature", "version", "entity_id", "as_of", "value"]
        )
        writer.writeheader()
        writer.writerows(rows)
    return path


def test_drifted_feature() -> None:
    result = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", AS_OF)

    assert result.exit_code == 3, result.output
    assert (
        "rsi_14 v1 psi 2.514531 0.200000 BREACH ks 0.250000 0.300000 ok "
        "coverage 0.800000 0.900000 BREACH age_hours 6.000000 24.000000 ok"
    ) in result.output
    assert (
        "promotion blocked — rsi_14 v1 (psi 2.514531 > 0.200000; coverage 0.800000 < 0.900000)"
    ) in result.output
    assert result.output.index("rsi_14 v1 psi") < result.output.index("atr_14_pct v1 psi")


def test_stable_feature_passes(tmp_path: Path) -> None:
    rows = [row for row in _read_rows() if row["feature"] == "atr_14_pct"]
    path = _write_rows(tmp_path / "stable.csv", rows)

    result = _run("--policy", str(POLICY), "--input", str(path), "--as-of", AS_OF)

    assert result.exit_code == 0, result.output
    assert (
        "atr_14_pct v1 psi 0.000000 0.200000 ok ks 0.000000 0.300000 ok "
        "coverage 1.000000 0.900000 ok age_hours 12.000000 24.000000 ok"
    ) in result.output
    assert "promotion blocked" not in result.output


def test_psi_edges() -> None:
    reference = list(range(20))
    current = list(range(5, 21))
    ref_counts, cur_counts = psi_bin_counts(reference, current)

    assert ref_counts == [4, 4, 4, 4, 4]
    assert cur_counts == [0, 3, 4, 4, 5]
    assert psi(reference, current) == pytest.approx(2.514531, abs=5e-7)

    ref_share = max(4 / 20, 1e-6)
    cur_share = max(0 / 16, 1e-6)
    first_bin = (cur_share - ref_share) * math.log(cur_share / ref_share)
    assert first_bin == pytest.approx(2.4412, abs=5e-4)


def test_ks_and_coverage_units() -> None:
    assert ks(range(20), range(20)) == 0.0
    assert ks(range(20), range(5, 21)) == pytest.approx(0.25)
    assert coverage(["E01", "E01", "E02"], 4) == pytest.approx(0.5)
    with pytest.raises(DriftInputError, match="exceed universe_size"):
        coverage(["E01", "E02", "E03"], 2)


def test_asof_clock(tmp_path: Path) -> None:
    early = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", "2026-02-08T00:00:00Z")
    assert early.exit_code == 3, early.output
    assert (
        "insufficient data — no current window for rsi_14 v1 at or before 2026-02-08T00:00:00Z"
    ) in early.output

    late = _run(
        "--policy",
        str(POLICY),
        "--input",
        str(ROWS),
        "--as-of",
        "2026-02-20T00:00:00Z",
    )
    assert late.exit_code == 3, late.output
    assert "age_hours 246.000000 24.000000 BREACH" in late.output
    assert "age_hours 246.000000 > 24.000000" in late.output


def test_no_baseline_rows(tmp_path: Path) -> None:
    rows = [
        row for row in _read_rows() if row["feature"] == "rsi_14" and row["as_of"] == RSI_CURRENT
    ]
    path = _write_rows(tmp_path / "current-only.csv", rows)

    result = _run("--policy", str(POLICY), "--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 3, result.output
    assert "insufficient data — no baseline rows for rsi_14 v1" in result.output


def test_short_baseline_is_refused(tmp_path: Path) -> None:
    rows = _read_rows()
    keep: list[dict[str, str]] = []
    short_entities = {"E01", "E02", "E03", "E04"}
    for row in rows:
        if row["feature"] != "rsi_14" or row["as_of"] != BASELINE:
            keep.append(row)
        elif row["entity_id"] in short_entities:
            keep.append(row)
    path = _write_rows(tmp_path / "short.csv", keep)

    result = _run("--policy", str(POLICY), "--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 3, result.output
    assert ("insufficient data — baseline for rsi_14 v1 has 4 values, needs 10") in result.output


def test_duplicate_entity_names_the_window(tmp_path: Path) -> None:
    rows = _read_rows()
    duplicated = [
        row
        for row in rows
        if row["feature"] == "rsi_14" and row["as_of"] == RSI_CURRENT and row["entity_id"] == "E03"
    ][0]
    path = _write_rows(tmp_path / "duplicate.csv", rows + [duplicated])

    result = _run("--policy", str(POLICY), "--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 2, result.output
    assert (
        "invalid input — duplicate entity E03 in rsi_14 v1 window 2026-02-09T18:00:00Z"
    ) in result.output


def test_negative_age_is_an_error() -> None:
    with pytest.raises(DriftInputError, match="negative age") as excinfo:
        freshness_hours(
            datetime(2026, 2, 11, tzinfo=timezone.utc),
            datetime(2026, 2, 10, tzinfo=timezone.utc),
        )
    message = str(excinfo.value)
    assert "latest 2026-02-11T00:00:00Z" in message
    assert "after as_of 2026-02-10T00:00:00Z" in message


def test_invalid_policy_names_the_missing_key(tmp_path: Path) -> None:
    policy = json.loads(POLICY.read_text(encoding="utf-8"))
    policy.pop("psi_max")
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")

    result = _run("--policy", str(path), "--input", str(ROWS), "--as-of", AS_OF)
    assert result.exit_code == 2, result.output
    assert "invalid policy — psi_max missing" in result.output

    with pytest.raises(DriftPolicyError, match="unknown key"):
        load_policy(_write_policy(tmp_path / "unknown.json", {**policy, "psi_max": 1, "x": 1}))


def _write_policy(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_naive_as_of_is_rejected() -> None:
    result = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", "2026-02-10T00:00:00")
    assert result.exit_code == 2, result.output
    assert "must include a timezone offset" in result.output


def test_empty_rows_file_is_insufficient_data(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    path.write_text("feature,version,entity_id,as_of,value\n", encoding="utf-8")

    result = _run("--policy", str(POLICY), "--input", str(path), "--as-of", AS_OF)
    assert result.exit_code == 3, result.output
    assert "insufficient data — no rows" in result.output

    with pytest.raises(DriftDataError):
        load_rows_csv(path)


def test_determinism_and_hash_sensitivity() -> None:
    first = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", AS_OF)
    second = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", AS_OF)
    assert first.exit_code == second.exit_code == 3
    assert first.output == second.output

    rows = load_rows_csv(ROWS)
    policy, _ = load_policy(POLICY)
    report = evaluate(rows, policy, as_of=CLOCK)
    again = evaluate(rows, policy, as_of=CLOCK)
    assert drift_hash(report) == drift_hash(again)
    assert [metric.name for metric in report.pairs[0].metrics] == [
        "psi",
        "ks",
        "coverage",
        "age_hours",
    ]

    moved = [
        type(row)(
            feature=row.feature,
            version=row.version,
            entity_id=row.entity_id,
            as_of=row.as_of,
            value=row.value * 1.01
            if row.feature == "atr_14_pct"
            and row.as_of == datetime(2026, 2, 9, 12, tzinfo=timezone.utc)
            and row.entity_id == "E20"
            else row.value,
        )
        for row in rows
    ]
    assert drift_hash(evaluate(moved, policy, as_of=CLOCK)) != drift_hash(report)


def test_provenance_footer() -> None:
    result = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", AS_OF)
    assert result.exit_code == 3, result.output

    policy_hash = hashlib.sha256(POLICY.read_bytes()).hexdigest()
    assert f"policy {POLICY} sha256={policy_hash}" in result.output
    assert "as_of 2026-02-10T00:00:00Z" in result.output
    assert (
        "window rsi_14 v1 baseline 2026-01-10T00:00:00Z n=20 current 2026-02-09T18:00:00Z n=16"
    ) in result.output
    assert "window atr_14_pct v1 baseline 2026-01-10T00:00:00Z n=20 " in result.output
    assert "drift_hash " in result.output


def test_json_output_carries_the_verdict() -> None:
    result = _run("--policy", str(POLICY), "--input", str(ROWS), "--as-of", AS_OF, "--json")
    assert result.exit_code == 3, result.output
    payload = json.loads(result.output)

    assert payload["as_of"] == "2026-02-10T00:00:00Z"
    assert payload["breached"] is True
    assert [pair["feature"] for pair in payload["pairs"]] == ["rsi_14", "atr_14_pct"]
    rsi = payload["pairs"][0]
    assert rsi["baseline"] == {"as_of": "2026-01-10T00:00:00Z", "count": 20}
    assert rsi["current"] == {"as_of": "2026-02-09T18:00:00Z", "count": 16}
    assert [metric["name"] for metric in rsi["metrics"]] == [
        "psi",
        "ks",
        "coverage",
        "age_hours",
    ]
    assert [metric["breached"] for metric in rsi["metrics"]] == [
        True,
        False,
        True,
        False,
    ]
    assert len(payload["drift_hash"]) == 64


def _metric(name: str, value: float) -> MetricResult:
    return MetricResult(
        name=name, value=value, threshold=0.5, breached=False, comparison="<="
    )


def _pair(feature: str, metrics: tuple[MetricResult, ...]) -> FeatureSlo:
    return FeatureSlo(
        feature=feature,
        version="v1",
        baseline_as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        current_as_of=datetime(2026, 1, 2, tzinfo=timezone.utc),
        baseline_count=10,
        current_count=10,
        metrics=metrics,
    )


def _report(pairs: tuple[FeatureSlo, ...]) -> SloReport:
    return SloReport(
        as_of=datetime(2026, 1, 3, tzinfo=timezone.utc), pairs=pairs
    )


def test_drift_hash_is_order_independent() -> None:
    """The same logical report must fingerprint the same (#611)."""

    forward = _report(
        (
            _pair("a", (_metric("psi", 0.1), _metric("ks", 0.2))),
            _pair("b", (_metric("psi", 0.3), _metric("ks", 0.4))),
        )
    )
    reverse = _report(
        (
            _pair("b", (_metric("ks", 0.4), _metric("psi", 0.3))),
            _pair("a", (_metric("ks", 0.2), _metric("psi", 0.1))),
        )
    )

    assert drift_hash(forward) == drift_hash(reverse)
    assert forward.to_dict()["drift_hash"] == reverse.to_dict()["drift_hash"]


def test_drift_hash_still_separates_different_content() -> None:
    """Sorting must not collapse distinct reports onto one fingerprint (#611)."""

    base = _report(
        (
            _pair("a", (_metric("psi", 0.1), _metric("ks", 0.2))),
            _pair("b", (_metric("psi", 0.3), _metric("ks", 0.4))),
        )
    )
    changed_value = _report(
        (
            _pair("a", (_metric("psi", 0.1), _metric("ks", 0.2))),
            _pair("b", (_metric("psi", 0.3), _metric("ks", 0.5))),
        )
    )
    added_pair = _report(
        (
            _pair("a", (_metric("psi", 0.1), _metric("ks", 0.2))),
            _pair("b", (_metric("psi", 0.3), _metric("ks", 0.4))),
            _pair("c", (_metric("psi", 0.5),)),
        )
    )

    fingerprints = {
        drift_hash(base),
        drift_hash(changed_value),
        drift_hash(added_pair),
    }
    assert len(fingerprints) == 3


def test_drift_hash_is_hashseed_stable() -> None:
    """Two processes with different ``PYTHONHASHSEED`` must agree (#611)."""

    script = textwrap.dedent(
        """
        from datetime import datetime, timezone

        from janus.analysis.drift import FeatureSlo, MetricResult, SloReport

        def metric(name, value):
            return MetricResult(name, value, 0.5, False, "<=")

        def pair(feature, metrics):
            return FeatureSlo(
                feature,
                "v1",
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 2, tzinfo=timezone.utc),
                10,
                10,
                metrics,
            )

        report = SloReport(
            datetime(2026, 1, 3, tzinfo=timezone.utc),
            (
                pair("b", (metric("ks", 0.4), metric("psi", 0.3))),
                pair("a", (metric("psi", 0.1), metric("ks", 0.2))),
            ),
        )
        print(report.to_dict()["drift_hash"])
        """
    )

    import janus

    source_root = str(Path(janus.__file__).resolve().parents[1])
    outputs = []
    for seed in ("0", "1"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = os.pathsep.join(
            [source_root, *filter(None, [env.get("PYTHONPATH")])]
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout.strip())

    assert outputs[0] == outputs[1]
    assert len(outputs[0]) == 64
