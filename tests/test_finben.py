"""FinBen adapter: the shared scorer, the subset rule, and the stated exclusion.

FinBen content is operator-supplied and never committed, so datasets here are
written to ``tmp_path``. The adapter reuses #49's shape and scorer; see
``docs/EVAL.md`` for the answer-type exclusion rule.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval import financebench, finben
from janus.eval.financebench import BenchmarkItem, FinanceBenchError

runner = CliRunner()


def _payload(count: int = 3) -> dict[str, object]:
    return {
        "benchmark": "finben",
        "release": "synthetic-2026-01",
        "items": [
            {
                "id": f"fb-{index:03d}",
                "question": f"Synthetic item: finben question {index}?",
                "gold": str(index),
                "as_of": f"2026-02-0{index}T00:00:00+00:00",
            }
            for index in range(1, count + 1)
        ],
    }


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "finben.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_imports_the_shared_scorer_instead_of_copying_it() -> None:
    assert finben.score is financebench.score
    assert finben.BenchmarkItem is financebench.BenchmarkItem


def test_gold_arm_scores_one_and_a_wrong_answer_scores_zero() -> None:
    items = [
        BenchmarkItem(
            id=f"fb-{index:03d}",
            question=f"Synthetic item: finben question {index}?",
            gold=str(index),
            as_of=datetime.fromisoformat(f"2026-02-0{index}T00:00:00+00:00"),
        )
        for index in (1, 2, 3)
    ]

    gold = finben.run_arm(items, arm="gold", limit=50, dataset="synthetic", excluded=0)
    assert gold["n"] == 3
    assert gold["correct"] == 3
    assert gold["accuracy"] == 1.0
    assert gold["excluded"] == 0

    wrong = finben.score(items, {item.id: "not the gold" for item in items})
    assert wrong["correct"] == 0
    assert wrong["accuracy"] == 0.0


def test_report_carries_the_required_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))

    report = finben.evaluate(path, arm="gold", limit=50)

    for key in (
        "dataset",
        "arm",
        "limit",
        "n",
        "correct",
        "accuracy",
        "id_list",
        "excluded",
    ):
        assert key in report, key
    assert report["dataset"] == str(path)
    assert report["arm"] == "gold"
    assert report["limit"] == 50
    assert report["n"] == 3
    assert report["id_list"] == ["fb-001", "fb-002", "fb-003"]
    assert report["excluded"] == 0


def test_limit_keeps_released_order(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(5))

    report = finben.evaluate(path, limit=2)

    assert report["limit"] == 2
    assert report["n"] == 2
    assert report["id_list"] == ["fb-001", "fb-002"]


def test_unsupported_answer_types_are_counted_not_silently_dropped(
    tmp_path: Path,
) -> None:
    payload = _payload(3)
    assert isinstance(payload["items"], list)
    payload["items"][0]["gold"] = ["120.5", "121.0"]
    path = _write(tmp_path, payload)

    report = finben.evaluate(path)

    assert report["n"] == 2
    assert report["id_list"] == ["fb-002", "fb-003"]
    assert report["excluded"] == 1
    assert report["accuracy"] == 1.0


def test_a_dataset_with_only_excluded_answers_is_an_error(tmp_path: Path) -> None:
    payload = _payload(2)
    assert isinstance(payload["items"], list)
    for row in payload["items"]:
        row["gold"] = {"value": row["gold"]}
    path = _write(tmp_path, payload)

    with pytest.raises(FinanceBenchError) as error:
        finben.evaluate(path)

    assert "no scorable items" in str(error.value)


def test_missing_dataset_names_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    with pytest.raises(FinanceBenchError) as error:
        finben.evaluate(missing)

    assert str(missing) in str(error.value)


def test_empty_dataset_is_an_error_not_a_zero_score(tmp_path: Path) -> None:
    path = _write(tmp_path, {"items": []})

    with pytest.raises(FinanceBenchError) as error:
        finben.evaluate(path)

    assert "no scorable items" in str(error.value)


def test_duplicate_id_after_the_limit_still_fails(tmp_path: Path) -> None:
    payload = _payload(3)
    assert isinstance(payload["items"], list)
    payload["items"][2]["id"] = payload["items"][0]["id"]
    path = _write(tmp_path, payload)

    with pytest.raises(FinanceBenchError) as error:
        finben.evaluate(path, limit=2)

    assert payload["items"][0]["id"] in str(error.value)


def test_missing_gold_is_refused(tmp_path: Path) -> None:
    payload = _payload(1)
    assert isinstance(payload["items"], list)
    del payload["items"][0]["gold"]
    path = _write(tmp_path, payload)

    with pytest.raises(FinanceBenchError) as error:
        finben.evaluate(path)

    assert "gold" in str(error.value)


def test_cli_json_report_carries_the_required_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))

    result = runner.invoke(app, ["eval", "finben", "--dataset", str(path), "--json"])

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["n"] == 3
    assert report["correct"] == 3
    assert report["accuracy"] == 1.0
    assert report["arm"] == "gold"
    assert report["limit"] == 50
    assert report["id_list"] == ["fb-001", "fb-002", "fb-003"]
    assert report["excluded"] == 0


def test_cli_missing_dataset_exits_nonzero_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    result = runner.invoke(app, ["eval", "finben", "--dataset", str(missing), "--json"])

    assert result.exit_code != 0
    assert str(missing) in result.output


def test_docs_state_the_exclusion_rule_and_the_report_field() -> None:
    doc = (Path(__file__).resolve().parent.parent / "docs" / "EVAL.md").read_text(
        encoding="utf-8"
    )

    marker = "\n## FinBen\n"
    assert marker in doc
    section = doc.split(marker, 1)[1].split("\n## ", 1)[0]
    for name in finben.EXCLUDED_ANSWER_TYPES:
        assert name in section
    assert "`excluded`" in section
    assert "first 50" in section
