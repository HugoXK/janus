from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from janus.analysis.event_templates import (
    EVENT_TYPES,
    EventTemplateDataError,
    EventTemplateInputError,
    TemplateInsufficient,
    TemplateNotFound,
    apply_template,
    build_templates,
    load_events_csv,
    load_template,
)

UTC = timezone.utc
AS_OF = datetime(2026, 4, 1, tzinfo=UTC)
HEADER = "event_id,entity_id,event_type,event_date,resolved_at,surprise_pct\n"


def panel(symbols=("AAA", "BBB"), sessions=300) -> pd.DataFrame:
    index = pd.date_range("2025-01-01", periods=sessions, freq="B", tz="UTC")
    data = {
        symbol: [100.0 + offset * (0.2 if symbol == "AAA" else 0.1) for offset in range(sessions)]
        for symbol in symbols
    }
    return pd.DataFrame(data, index=index)


def events(path: Path, body: str) -> tuple:
    path.write_text(HEADER + body, encoding="utf-8")
    return load_events_csv(path)


def build(prices, rows, **kwargs):
    options = {"as_of": AS_OF, "windows": (1,), "min_n": 1}
    options.update(kwargs)
    return build_templates(rows, prices, **options)


def test_event_types_are_the_documented_five() -> None:
    assert EVENT_TYPES == ("earnings", "guidance", "ma", "litigation", "insider")


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ("e1,AAA,merge,2026-01-05T00:00:00Z,2026-01-05T00:00:00Z,1\n", "line 2"),
        (
            "e1,AAA,earnings,2026-01-05T00:00:00Z,2026-01-05T00:00:00Z,1\n"
            "e1,AAA,earnings,2026-01-06T00:00:00Z,2026-01-06T00:00:00Z,1\n",
            "duplicate event_id",
        ),
        ("e1,AAA,earnings,2026-01-06T00:00:00Z,2026-01-05T00:00:00Z,1\n", "resolved_at"),
        ("e1,AAA,earnings,2026-01-06T00:00:00Z,2026-01-06T00:00:00Z,nan\n", "not finite"),
        ("e1,AAA,earnings,2026-01-06T00:00:00Z,2026-01-06T00:00:00,1\n", "no timezone"),
        ("e1,AAA,earnings,not-a-date,2026-01-06T00:00:00Z,1\n", "not a timestamp"),
    ],
)
def test_loader_names_the_offending_line(tmp_path: Path, body: str, needle: str) -> None:
    with pytest.raises(EventTemplateInputError, match=needle):
        events(tmp_path / "events.csv", body)


def test_loader_rejects_missing_columns_and_unreadable_input(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text(HEADER, encoding="utf-8")
    with pytest.raises(EventTemplateInputError, match="no rows"):
        load_events_csv(empty)
    short = tmp_path / "short.csv"
    short.write_text("event_id,entity_id\n", encoding="utf-8")
    with pytest.raises(EventTemplateInputError, match="missing column"):
        load_events_csv(short)
    with pytest.raises(EventTemplateInputError, match="cannot read"):
        load_events_csv(tmp_path / "absent.csv")


def test_buckets_and_provenance(tmp_path: Path) -> None:
    rows = events(
        tmp_path / "events.csv",
        "e1,AAA,earnings,2026-01-05T00:00:00Z,2026-01-05T00:00:00Z,3\n"
        "e2,AAA,earnings,2026-01-06T00:00:00Z,2026-01-06T00:00:00Z,-3\n"
        "e3,AAA,earnings,2026-01-07T00:00:00Z,2026-01-07T00:00:00Z,0.5\n",
    )
    template = build(panel(), rows)
    assert {cell.surprise_bucket for cell in template.cells} == {
        "positive",
        "negative",
        "in-line",
    }
    assert all(cell.status == "ok" for cell in template.cells)
    payload = template.to_dict()
    assert payload["provenance"]["events"] == 3
    assert payload["provenance"]["excluded"] == {
        "missing_forward_price": 0,
        "unknown_regime": 0,
    }
    assert payload["windows"] == [1] and template.after_as_of == 0


def test_quantiles_use_linear_interpolation(tmp_path: Path) -> None:
    prices = panel()
    rows = events(
        tmp_path / "q.csv",
        "a,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,5\n"
        "b,AAA,earnings,2026-02-03T00:00:00Z,2026-02-03T00:00:00Z,5\n"
        "c,AAA,earnings,2026-02-04T00:00:00Z,2026-02-04T00:00:00Z,5\n",
    )
    cell = build(prices, rows).cells[0]
    ordered = sorted(
        prices["AAA"].iloc[prices.index.get_loc(pd.Timestamp(stamp)) + 1]
        / prices["AAA"].iloc[prices.index.get_loc(pd.Timestamp(stamp))]
        - 1.0
        for stamp in ("2026-02-02T00:00:00Z", "2026-02-03T00:00:00Z", "2026-02-04T00:00:00Z")
    )
    assert cell.n == 3 and cell.stdev is not None
    assert cell.quantiles["p50"] == pytest.approx(ordered[1], abs=1e-12)
    assert cell.quantiles["p10"] == pytest.approx(
        ordered[0] + (ordered[1] - ordered[0]) * 0.2, abs=1e-12
    )


def test_thin_and_absent_cells_are_errors(tmp_path: Path) -> None:
    rows = events(
        tmp_path / "thin.csv",
        "e1,AAA,earnings,2026-01-05T00:00:00Z,2026-01-05T00:00:00Z,3\n",
    )
    thin = build(panel(), rows, min_n=5)
    assert thin.cells[0].status == "insufficient_sample"
    with pytest.raises(TemplateInsufficient) as excinfo:
        apply_template(thin, event_type="earnings", regime="range", surprise_pct=3.0)
    assert (excinfo.value.n, excinfo.value.min_n) == (1, 5)
    ready = build(panel(), rows)
    with pytest.raises(TemplateNotFound, match="event_type=ma"):
        apply_template(ready, event_type="ma", regime="range", surprise_pct=3.0)
    with pytest.raises(EventTemplateInputError, match="unknown event_type"):
        apply_template(ready, event_type="storm", regime="range", surprise_pct=3.0)


def test_exclusions_and_as_of_truncation(tmp_path: Path) -> None:
    prices = panel()
    rows = events(
        tmp_path / "ex.csv",
        "early,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,3\n"
        "future,AAA,earnings,2026-02-03T00:00:00Z,2026-05-01T00:00:00Z,3\n"
        "lastbar,AAA,earnings,2026-02-24T00:00:00Z,2026-02-24T00:00:00Z,3\n",
    )
    template = build(prices, rows, windows=(5,))
    assert template.after_as_of == 1
    assert template.to_dict()["provenance"]["excluded"]["missing_forward_price"] == 1

    sparse = panel(symbols=("AAA",))
    sparse["CCC"] = float("nan")
    sparse.loc[sparse.index[-3], "CCC"] = 10.0
    unknown = events(
        tmp_path / "u.csv",
        "u1,CCC,ma,2026-02-24T00:00:00Z,2026-02-24T00:00:00Z,1\n",
    )
    excluded = build(sparse, unknown).to_dict()["provenance"]["excluded"]
    assert excluded["unknown_regime"] == 1


def test_benchmark_return_is_subtracted(tmp_path: Path) -> None:
    prices = panel()
    rows = events(
        tmp_path / "b.csv",
        "e1,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,3\n",
    )
    raw = build(prices, rows)
    net = build(prices, rows, benchmark="BBB")
    start = prices.index.get_loc(pd.Timestamp("2026-02-02T00:00:00Z"))
    expected = prices["AAA"].iloc[start + 1] / prices["AAA"].iloc[start] - 1.0
    bench = prices["BBB"].iloc[start + 1] / prices["BBB"].iloc[start] - 1.0
    assert raw.cells[0].mean == pytest.approx(expected, abs=1e-12)
    assert net.cells[0].mean == pytest.approx(expected - bench, abs=1e-12)


def test_naive_as_of_is_refused(tmp_path: Path) -> None:
    rows = events(
        tmp_path / "n.csv",
        "e1,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,3\n",
    )
    with pytest.raises(EventTemplateInputError, match="timezone-aware"):
        build_templates(rows, panel(), as_of=datetime(2026, 4, 1))


def test_output_is_byte_identical_across_runs_orders_and_future_rows(tmp_path: Path) -> None:
    prices = panel()
    rows = events(
        tmp_path / "d.csv",
        "b,AAA,earnings,2026-02-04T00:00:00Z,2026-02-04T00:00:00Z,4\n"
        "a,AAA,earnings,2026-02-03T00:00:00Z,2026-02-03T00:00:00Z,-4\n",
    )
    first = json.dumps(build(prices, rows).to_dict(), sort_keys=True)
    reordered = json.dumps(build(prices, tuple(reversed(rows))).to_dict(), sort_keys=True)
    assert first == reordered
    later = prices.copy()
    later.loc[pd.Timestamp("2026-05-01T00:00:00Z")] = 9_999.0
    assert json.dumps(build(later, rows).to_dict(), sort_keys=True) == first
    with_future = events(
        tmp_path / "d2.csv",
        "b,AAA,earnings,2026-02-04T00:00:00Z,2026-02-04T00:00:00Z,4\n"
        "a,AAA,earnings,2026-02-03T00:00:00Z,2026-02-03T00:00:00Z,-4\n"
        "z,AAA,earnings,2026-05-04T00:00:00Z,2026-05-04T00:00:00Z,4\n",
    )
    assert json.dumps(build(prices, with_future).to_dict(), sort_keys=True) == first


def test_template_round_trip_and_tamper(tmp_path: Path) -> None:
    rows = events(
        tmp_path / "r.csv",
        "e1,AAA,earnings,2026-01-05T00:00:00Z,2026-01-05T00:00:00Z,3\n"
        "e2,AAA,earnings,2026-01-06T00:00:00Z,2026-01-06T00:00:00Z,3\n",
    )
    template = build(panel(), rows)
    path = tmp_path / "template.json"
    payload = template.to_dict()
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    assert load_template(path).to_dict() == payload
    path.write_text(json.dumps({**payload, "min_n": 99}), encoding="utf-8")
    with pytest.raises(EventTemplateDataError, match="digest mismatch"):
        load_template(path)


def test_impact_carries_hash_and_windows(tmp_path: Path) -> None:
    rows = events(
        tmp_path / "i.csv",
        "e1,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,3\n",
    )
    template = build(panel(), rows)
    impact = apply_template(template, event_type="earnings", regime="range", surprise_pct=3.0)
    assert impact.template_hash == template.to_dict()["template_hash"]
    assert [window.window for window in impact.windows] == [1]
    assert set(impact.windows[0].quantiles) == {"p10", "p25", "p50", "p75", "p90"}


def test_build_refuses_bad_parameters(tmp_path: Path) -> None:
    rows = events(
        tmp_path / "p.csv",
        "e1,AAA,earnings,2026-02-02T00:00:00Z,2026-02-02T00:00:00Z,3\n",
    )
    with pytest.raises(EventTemplateInputError, match="benchmark"):
        build_templates(rows, panel(), as_of=AS_OF, benchmark="ZZZ")
    with pytest.raises(EventTemplateInputError, match="min_n"):
        build_templates(rows, panel(), as_of=AS_OF, min_n=0)
    with pytest.raises(EventTemplateInputError, match="windows"):
        build_templates(rows, panel(), as_of=AS_OF, windows=(0,))
