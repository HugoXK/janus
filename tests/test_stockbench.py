"""StockBench adapter: the harness constant, the shared scorer, and the report.

StockBench content is operator-supplied and never committed, so the dataset
here is written to ``tmp_path``. The adapter reuses #49's shape and scorer; see
``docs/EVAL.md`` for the harness decision and the report fields.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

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
