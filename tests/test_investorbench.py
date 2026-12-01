"""InvestorBench adapter tests: shared scorer, stated exclusions, auditable ids.

InvestorBench content is operator-supplied and never committed, so datasets are
written to ``tmp_path``. See ``docs/EVAL.md`` for the exclusion and id rules.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval import financebench, finben, investorbench
from janus.eval.financebench import BenchmarkItem, FinanceBenchError

runner = CliRunner()


def _payload(count: int = 3, *, with_ids: bool = True) -> dict[str, object]:
    items = []
    for index in range(1, count + 1):
        row: dict[str, object] = {
            "question": f"Synthetic item: investorbench question {index}?",
            "gold": str(index),
            "as_of": f"2026-03-0{index}T00:00:00+00:00",
        }
        if with_ids:
            row["id"] = f"ib-{index:03d}"
        items.append(row)
    return {"benchmark": "investorbench", "release": "synthetic-2026-03", "items": items}


def _write(tmp_path: Path, payload: object, name: str = "investorbench.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_imports_the_shared_scorer_and_the_finben_exclusion_rule() -> None:
    assert investorbench.score is financebench.score
    assert investorbench.BenchmarkItem is financebench.BenchmarkItem
    assert investorbench.EXCLUDED_ANSWER_TYPES is finben.EXCLUDED_ANSWER_TYPES


def test_gold_arm_scores_one_and_a_wrong_answer_scores_zero() -> None:
    items = [
        BenchmarkItem(
            id=f"ib-{index:03d}",
            question=f"Synthetic item: investorbench question {index}?",
            gold=str(index),
            as_of=datetime.fromisoformat(f"2026-03-0{index}T00:00:00+00:00"),
        )
        for index in (1, 2, 3)
    ]

    gold = investorbench.run_arm(
        items, arm="gold", limit=50, dataset="synthetic", excluded=0, derived_ids=0
    )
    assert (gold["n"], gold["correct"], gold["accuracy"]) == (3, 3, 1.0)

    wrong = investorbench.score(items, {item.id: "not the gold" for item in items})
    assert wrong["correct"] == 0
    assert wrong["accuracy"] == 0.0


def test_report_carries_the_required_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))

    report = investorbench.evaluate(path, arm="gold", limit=50)

    for key in (
        "dataset",
        "arm",
        "limit",
        "n",
        "correct",
        "accuracy",
        "id_list",
        "excluded",
        "derived_ids",
    ):
        assert key in report, key
    assert report["dataset"] == str(path)
    assert report["limit"] == 50
    assert report["n"] == 3
    assert report["id_list"] == ["ib-001", "ib-002", "ib-003"]
    assert report["excluded"] == 0
    assert report["derived_ids"] == 0


def test_limit_keeps_released_order_and_sorts_the_ids(tmp_path: Path) -> None:
    payload = _payload(5)
    assert isinstance(payload["items"], list)
    payload["items"][0]["id"] = "ib-z"
    payload["items"][1]["id"] = "ib-a"
    path = _write(tmp_path, payload)

    report = investorbench.evaluate(path, limit=2)

    assert report["limit"] == 2
    assert report["n"] == 2
    assert report["id_list"] == ["ib-a", "ib-z"]


def test_unsupported_answer_types_are_counted_not_silently_dropped(
    tmp_path: Path,
) -> None:
    payload = _payload(3)
    assert isinstance(payload["items"], list)
    payload["items"][1]["gold"] = {"value": "2"}
    path = _write(tmp_path, payload)

    report = investorbench.evaluate(path)

    assert report["n"] == 2
    assert report["id_list"] == ["ib-001", "ib-003"]
    assert report["excluded"] == 1
    assert report["accuracy"] == 1.0


def test_each_unsupported_type_is_excluded(tmp_path: Path) -> None:
    for index, gold in enumerate((["1", "2"], {"value": "1"}, True, None)):
        payload = _payload(2)
        assert isinstance(payload["items"], list)
        payload["items"][0]["gold"] = gold
        path = _write(tmp_path, payload, name=f"case-{index}.json")

        report = investorbench.evaluate(path)

        assert report["n"] == 1, gold
        assert report["excluded"] == 1, gold
        assert report["id_list"] == ["ib-002"], gold


def test_missing_ids_are_derived_from_position_and_counted(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(2, with_ids=False))

    report = investorbench.evaluate(path)

    assert report["id_list"] == ["investorbench-0000", "investorbench-0001"]
    assert report["derived_ids"] == 2
    assert report["n"] == 2


def test_mixed_ids_keep_the_file_id_where_present(tmp_path: Path) -> None:
    payload = _payload(2)
    assert isinstance(payload["items"], list)
    del payload["items"][1]["id"]
    path = _write(tmp_path, payload)

    report = investorbench.evaluate(path)

    assert report["id_list"] == ["ib-001", "investorbench-0001"]
    assert report["derived_ids"] == 1


def test_a_derived_id_that_collides_still_fails(tmp_path: Path) -> None:
    payload = _payload(2)
    assert isinstance(payload["items"], list)
    payload["items"][0]["id"] = "investorbench-0001"
    del payload["items"][1]["id"]
    path = _write(tmp_path, payload)

    with pytest.raises(FinanceBenchError) as error:
        investorbench.evaluate(path)

    assert "duplicate item id" in str(error.value)


def test_missing_dataset_names_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    with pytest.raises(FinanceBenchError) as error:
        investorbench.evaluate(missing)

    assert str(missing) in str(error.value)


def test_empty_dataset_is_an_error_not_a_zero_score(tmp_path: Path) -> None:
    path = _write(tmp_path, {"items": []})

    with pytest.raises(FinanceBenchError) as error:
        investorbench.evaluate(path)

    assert "no scorable items" in str(error.value)


def test_duplicate_id_after_the_limit_still_fails(tmp_path: Path) -> None:
    payload = _payload(3)
    assert isinstance(payload["items"], list)
    payload["items"][2]["id"] = payload["items"][0]["id"]
    path = _write(tmp_path, payload)

    with pytest.raises(FinanceBenchError) as error:
        investorbench.evaluate(path, limit=2)

    assert payload["items"][0]["id"] in str(error.value)


def test_cli_json_report_carries_the_required_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, _payload(3))

    result = runner.invoke(
        app, ["eval", "investorbench", "--dataset", str(path), "--json"]
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["n"] == 3
    assert report["correct"] == 3
    assert report["accuracy"] == 1.0
    assert report["arm"] == "gold"
    assert report["limit"] == 50
    assert report["id_list"] == ["ib-001", "ib-002", "ib-003"]
    assert report["excluded"] == 0
    assert report["derived_ids"] == 0


def test_cli_missing_dataset_exits_nonzero_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    result = runner.invoke(
        app, ["eval", "investorbench", "--dataset", str(missing), "--json"]
    )

    assert result.exit_code != 0
    assert str(missing) in result.output


def test_docs_state_the_exclusion_rule_and_the_report_fields() -> None:
    doc = (Path(__file__).resolve().parent.parent / "docs" / "EVAL.md").read_text(
        encoding="utf-8"
    )

    marker = "\n## InvestorBench\n"
    assert marker in doc
    section = doc.split(marker, 1)[1].split("\n## ", 1)[0]
    for name in investorbench.EXCLUDED_ANSWER_TYPES:
        assert name in section
    assert "`excluded`" in section
    assert "`derived_ids`" in section
    assert "first 50" in section
