from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
from typer.testing import CliRunner

from janus.cli import app

runner = CliRunner()
AS_OF = "2026-04-01T00:00:00Z"
EVENTS = (
    "event_id,entity_id,event_type,event_date,resolved_at,surprise_pct\n"
    "e1,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,4\n"
    "e2,AAA,earnings,2026-02-03T00:00:00Z,2026-02-03T00:00:00Z,-4\n"
    "e3,AAA,guidance,2026-02-04T00:00:00Z,2026-02-04T00:00:00Z,4\n"
)


def inputs(tmp_path: Path) -> tuple[Path, Path]:
    events = tmp_path / "events.csv"
    events.write_text(EVENTS, encoding="utf-8")
    index = pd.date_range("2025-01-01", periods=300, freq="B", tz="UTC")
    rows = [
        f"{stamp.date().isoformat()},{symbol},{100.0 + offset * step:.6f}"
        for symbol, step in (("AAA", 0.2), ("BBB", 0.1))
        for offset, stamp in enumerate(index)
    ]
    prices = tmp_path / "prices.csv"
    prices.write_text("date,symbol,close\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return events, prices


def run_template(tmp_path: Path, *extra: str, events: Path | None = None):
    events_path, prices = inputs(tmp_path)
    out = tmp_path / "template.json"
    result = runner.invoke(
        app,
        [
            "events",
            "template",
            "--events",
            str(events or events_path),
            "--prices",
            str(prices),
            "--as-of",
            AS_OF,
            "--out",
            str(out),
            "--min-n",
            "1",
            *extra,
        ],
    )
    return result, out, events or events_path, prices


def run_apply(out: Path, *extra: str, event_type: str = "earnings"):
    return runner.invoke(
        app,
        [
            "events",
            "apply",
            "--template",
            str(out),
            "--event-type",
            event_type,
            "--regime",
            "range",
            "--surprise-pct",
            "4.0",
            *extra,
        ],
    )


def test_template_then_apply_round_trip(tmp_path: Path) -> None:
    result, out, _, _ = run_template(tmp_path, "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["template_version"] == "v1"
    assert payload["provenance"]["events"] == 3
    assert out.exists()
    applied = run_apply(out, "--json")
    assert applied.exit_code == 0, applied.output
    impact = json.loads(applied.output)
    assert impact["template_hash"] == payload["template_hash"]
    assert impact["surprise_bucket"] == "positive"
    assert impact["windows"][0]["n"] == 1


def test_usage_errors_exit_2(tmp_path: Path) -> None:
    events, prices = inputs(tmp_path)
    naive = runner.invoke(
        app,
        [
            "events",
            "template",
            "--events",
            str(events),
            "--prices",
            str(prices),
            "--as-of",
            "2026-04-01T00:00:00",
            "--out",
            str(tmp_path / "t.json"),
        ],
    )
    assert naive.exit_code == 2 and "timezone" in naive.output.lower()
    bad = tmp_path / "bad.csv"
    bad.write_text(EVENTS.replace("earnings", "storm", 1), encoding="utf-8")
    unknown = runner.invoke(
        app,
        [
            "events",
            "template",
            "--events",
            str(bad),
            "--prices",
            str(prices),
            "--as-of",
            AS_OF,
            "--out",
            str(tmp_path / "u.json"),
        ],
    )
    assert unknown.exit_code == 2 and "unknown event_type" in unknown.output


def test_absent_cell_and_tampered_template_exit_3(tmp_path: Path) -> None:
    _, out, _, _ = run_template(tmp_path)
    missing = run_apply(out, event_type="ma")
    assert missing.exit_code == 3 and "no template cell" in missing.output
    raw = json.loads(out.read_text(encoding="utf-8"))
    raw["min_n"] = 42
    out.write_text(json.dumps(raw), encoding="utf-8")
    assert run_apply(out).exit_code == 3
    assert "digest mismatch" in run_apply(out).output


def test_thin_cell_exits_3_with_counts(tmp_path: Path) -> None:
    events, prices = inputs(tmp_path)
    out = tmp_path / "thin.json"
    built = runner.invoke(
        app,
        [
            "events",
            "template",
            "--events",
            str(events),
            "--prices",
            str(prices),
            "--as-of",
            AS_OF,
            "--out",
            str(out),
            "--min-n",
            "5",
        ],
    )
    assert built.exit_code == 0, built.output
    applied = run_apply(out)
    assert applied.exit_code == 3
    assert "n=1" in applied.output and "min_n=5" in applied.output


def test_future_rows_do_not_change_the_template(tmp_path: Path) -> None:
    result, out, events, prices = run_template(tmp_path, "--json")
    assert result.exit_code == 0, result.output
    first = json.loads(result.output)
    events.write_text(
        EVENTS + "later,AAA,earnings,2026-05-04T00:00:00Z,2026-05-04T00:00:00Z,4\n",
        encoding="utf-8",
    )
    with prices.open("a", encoding="utf-8") as handle:
        handle.write("2026-05-04,AAA,9999.0\n2026-05-04,BBB,9999.0\n")
    second, out2, _, _ = run_template(tmp_path, "--json", events=events)
    assert second.exit_code == 0, second.output
    assert json.loads(second.output) == first
    assert json.loads(out.read_text(encoding="utf-8")) == first
    assert json.loads(out2.read_text(encoding="utf-8")) == first
