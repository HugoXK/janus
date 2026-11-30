"""StockBench adapter: the harness constant, the shared scorer, and the report.

StockBench content is operator-supplied and never committed, so the dataset
here is written to ``tmp_path``. The adapter reuses #49's shape and scorer; see
``docs/EVAL.md`` for the harness decision and the report fields.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval import financebench, stockbench
from janus.eval.financebench import BenchmarkItem, FinanceBenchError


def _payload(count: int = 3) -> dict[str, object]:
    return {
        "benchmark": "stockbench",
        "release": "synthetic-2026-01",
        "items": [
            {
                "id": f"sb-{index:03d}",
                "question": f"Synthetic item: stockbench question {index}?",
                "gold": str(index),
                "as_of": f"2026-02-0{index}T00:00:00+00:00",
            }
            for index in range(1, count + 1)
        ],
    }


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Drop SGR escapes: rich paints ``--dataset`` as ``-`` + ``-dataset``.

    On CI the console forces colour, so the option name arrives split by escape
    codes and a bare substring check misses it; local runs are plain. Stripping
    first keeps the assertion about what the help lists, not how rich paints it.
    """

    return _ANSI.sub("", text)


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "stockbench.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_harness_is_one_of_the_two_known_values() -> None:
    assert stockbench.HARNESS in {"qa", "beliefbench"}
    assert set(stockbench.HARNESSES) == {"qa", "beliefbench"}


def test_chosen_harness_scores_through_the_shared_scorer() -> None:
    if stockbench.HARNESS != "qa":
        pytest.fail(
            f"HARNESS={stockbench.HARNESS!r} is declared but this adapter only "
            "implements the qa path; implement the beliefbench path or set qa"
        )
    # The import, not a local copy: the same function object #49 ships.
    assert stockbench.score is financebench.score
    assert stockbench.majority_baseline is financebench.majority_baseline

    items = [
        BenchmarkItem(
            id=f"sb-{index:03d}",
            question=f"Synthetic item: stockbench question {index}?",
            gold=str(index),
            as_of=datetime.fromisoformat(f"2026-02-0{index}T00:00:00+00:00"),
        )
        for index in (1, 2, 3)
    ]
    gold = stockbench.run_arm(
        items, arm="gold", limit=50, dataset="synthetic", excluded=[]
    )
    assert gold["n"] == 3
    assert gold["correct"] == 3
    assert gold["accuracy"] == 1.0

    # A deliberately wrong answer: the scorer #49 ships marks it wrong.
    wrong = stockbench.score(items, {item.id: "not the gold" for item in items})
    assert wrong["correct"] == 0
    assert wrong["accuracy"] == 0.0


def test_baseline_arm_uses_the_majority_gold() -> None:
    items = [
        BenchmarkItem(
            id=f"sb-{index:03d}",
            question=f"Synthetic item: stockbench question {index}?",
            gold=gold,
            as_of=datetime.fromisoformat("2026-02-01T00:00:00+00:00"),
        )
        for index, gold in enumerate(["1", "1", "2"], start=1)
    ]
    report = stockbench.run_arm(
        items, arm="baseline", limit=50, dataset="synthetic", excluded=[]
    )
    assert report["n"] == 3
    assert report["correct"] == 2
    assert report["accuracy"] == pytest.approx(2 / 3)


def test_report_carries_arm_limit_sorted_ids_and_excluded(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))
    report = stockbench.evaluate(path, arm="gold", limit=2)
    assert report["arm"] == "gold"
    assert report["limit"] == 2
    assert report["harness"] == stockbench.HARNESS
    assert report["n"] == 2
    assert report["id_list"] == ["sb-001", "sb-002"]
    assert report["excluded"] == ["sb-003"]


def test_missing_dataset_names_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"
    with pytest.raises(FinanceBenchError) as excinfo:
        stockbench.evaluate(missing)
    assert str(missing) in str(excinfo.value)


def test_empty_dataset_is_an_error_not_a_zero_score(tmp_path: Path) -> None:
    path = _write(tmp_path, {"items": []})
    with pytest.raises(FinanceBenchError):
        stockbench.evaluate(path)


def test_docs_name_the_same_harness() -> None:
    doc = (Path(__file__).resolve().parent.parent / "docs" / "EVAL.md").read_text(
        encoding="utf-8"
    )
    marker = "\n## StockBench\n"
    assert marker in doc
    section = doc.split(marker, 1)[1].split("\n## ", 1)[0]
    assert f'HARNESS = "{stockbench.HARNESS}"' in section
    other = "beliefbench" if stockbench.HARNESS == "qa" else "qa"
    assert f'HARNESS = "{other}"' not in section


def _section_text() -> str:
    doc = (Path(__file__).resolve().parent.parent / "docs" / "EVAL.md").read_text(
        encoding="utf-8"
    )
    return doc.split("\n## StockBench\n", 1)[1].split("\n## ", 1)[0]


def test_cli_lists_stockbench_and_its_options() -> None:
    runner = CliRunner()

    listing = runner.invoke(app, ["eval", "--help"])
    assert listing.exit_code == 0, listing.output
    assert "stockbench" in _plain(listing.output)

    detail = runner.invoke(app, ["eval", "stockbench", "--help"])
    assert detail.exit_code == 0, detail.output
    for option in ("--dataset", "--limit", "--arm", "--json"):
        assert option in _plain(detail.output)


def test_cli_missing_dataset_exits_non_zero_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    result = CliRunner().invoke(
        app, ["eval", "stockbench", "--dataset", str(missing)]
    )

    assert result.exit_code != 0
    assert f"dataset not found: {missing}" in result.output


def test_cli_empty_dataset_exits_non_zero_naming_the_path(tmp_path: Path) -> None:
    path = _write(tmp_path, {"items": []})

    result = CliRunner().invoke(
        app, ["eval", "stockbench", "--dataset", str(path), "--json"]
    )

    assert result.exit_code != 0
    assert f"dataset has no items: {path}" in result.output


def test_cli_json_report_carries_the_documented_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))

    result = CliRunner().invoke(
        app,
        ["eval", "stockbench", "--dataset", str(path), "--limit", "2", "--json"],
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert set(report) >= {
        "dataset",
        "harness",
        "arm",
        "limit",
        "n",
        "correct",
        "accuracy",
        "id_list",
        "excluded",
    }
    assert report["dataset"] == str(path)
    assert report["harness"] == stockbench.HARNESS
    assert report["arm"] == "gold"
    assert report["limit"] == 2
    assert report["n"] == 2
    assert report["id_list"] == ["sb-001", "sb-002"]
    assert report["excluded"] == ["sb-003"]


def test_cli_text_report_carries_the_documented_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))

    result = CliRunner().invoke(
        app, ["eval", "stockbench", "--dataset", str(path), "--limit", "2"]
    )

    assert result.exit_code == 0, result.output
    for field in ("dataset", "harness", "arm", "limit", "n", "correct", "accuracy"):
        assert f"{field}=" in result.output
    assert "sb-001" in result.output and "sb-003" in result.output


def test_cli_baseline_arm_scores_the_majority(tmp_path: Path) -> None:
    payload = _payload(3)
    payload["items"][1]["gold"] = "1"  # golds become 1, 1, 2
    path = _write(tmp_path, payload)

    result = CliRunner().invoke(
        app,
        ["eval", "stockbench", "--dataset", str(path), "--arm", "baseline", "--json"],
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["arm"] == "baseline"
    assert report["n"] == 3
    assert report["correct"] == 2
    assert report["accuracy"] == pytest.approx(2 / 3)


def test_unknown_harness_value_is_refused_instead_of_defaulted() -> None:
    items = [
        BenchmarkItem(
            id="sb-001",
            question="Synthetic item: stockbench question 1?",
            gold="1",
            as_of=datetime.fromisoformat("2026-02-01T00:00:00+00:00"),
        )
    ]

    original = stockbench.HARNESS
    try:
        stockbench.HARNESS = "not-a-harness"
        with pytest.raises(FinanceBenchError) as excinfo:
            stockbench.run_arm(
                items, arm="gold", limit=50, dataset="synthetic", excluded=[]
            )
        assert "HARNESSES" in str(excinfo.value)

        # Known vocabulary, not implemented here: still refuses, does not default.
        stockbench.HARNESS = "beliefbench"
        with pytest.raises(FinanceBenchError) as excinfo:
            stockbench.run_arm(
                items, arm="gold", limit=50, dataset="synthetic", excluded=[]
            )
        assert "not implemented" in str(excinfo.value)
    finally:
        stockbench.HARNESS = original


def test_docs_say_the_loader_validates_every_row_before_the_limit() -> None:
    assert "validates every row before the limit" in _section_text()
