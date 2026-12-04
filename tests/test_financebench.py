"""FinanceBench adapter and QA scorer: the subset and the matching rule.

The dataset itself is third-party licensed content and is never committed; the
fixture here is synthetic and exists only to exercise parse -> as-of stamp ->
score -> report. See `docs/EVAL.md`.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.financebench import (
    BenchmarkItem,
    answer_matches,
    FinanceBenchError,
    FinanceBenchFormatError,
    load_financebench,
    majority_baseline,
    run_arm,
    score,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MINI = FIXTURES / "financebench-mini.json"
runner = CliRunner()


def _item(
    item_id: str,
    *,
    gold: object = "1.2",
    question: str = "Synthetic item: what is the value?",
    as_of: str = "2026-02-01T00:00:00+00:00",
) -> BenchmarkItem:
    return BenchmarkItem(
        id=item_id,
        question=question,
        gold=gold,
        as_of=datetime.fromisoformat(as_of),
    )


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _dataset(count: int) -> list[dict[str, object]]:
    return [
        {
            "id": f"syn-{index:03d}",
            "question": f"Synthetic item: question {index}?",
            "gold": str(index),
            "as_of": "2026-02-01T00:00:00+00:00",
        }
        for index in range(count)
    ]


# --- loading -------------------------------------------------------------


def test_load_keeps_released_order_and_truncates_to_the_limit(tmp_path: Path) -> None:
    path = _write(tmp_path, {"items": _dataset(5)})

    items = load_financebench(path, limit=2)

    assert [item.id for item in items] == ["syn-000", "syn-001"]


def test_default_limit_is_the_documented_fifty(tmp_path: Path) -> None:
    path = _write(tmp_path, _dataset(60))

    items = load_financebench(path)

    assert len(items) == 50
    assert items[-1].id == "syn-049"


def test_missing_dataset_names_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    with pytest.raises(FinanceBenchError) as error:
        load_financebench(missing)

    assert str(missing) in str(error.value)
    assert not isinstance(error.value, FinanceBenchFormatError)


def test_empty_dataset_is_an_error_not_a_zero_score(tmp_path: Path) -> None:
    path = _write(tmp_path, {"items": []})

    with pytest.raises(FinanceBenchError) as error:
        load_financebench(path)

    assert "no items" in str(error.value).lower()


def test_duplicate_ids_are_refused(tmp_path: Path) -> None:
    rows = _dataset(2)
    rows[1]["id"] = rows[0]["id"]
    path = _write(tmp_path, rows)

    with pytest.raises(FinanceBenchFormatError) as error:
        load_financebench(path)

    assert rows[0]["id"] in str(error.value)


def test_duplicate_id_after_the_limit_is_still_refused(tmp_path: Path) -> None:
    rows = _dataset(5)
    rows[4]["id"] = rows[0]["id"]
    path = _write(tmp_path, rows)

    with pytest.raises(FinanceBenchFormatError, match="duplicate item id"):
        load_financebench(path, limit=2)
    with pytest.raises(FinanceBenchFormatError, match="duplicate item id"):
        load_financebench(path, limit=50)


def test_non_object_row_after_the_limit_is_refused(tmp_path: Path) -> None:
    rows: list[object] = _dataset(3)
    rows.append("not an object")
    path = _write(tmp_path, rows)

    with pytest.raises(FinanceBenchFormatError, match="must be a JSON object"):
        load_financebench(path, limit=1)


def test_naive_as_of_is_refused(tmp_path: Path) -> None:
    rows = _dataset(1)
    rows[0]["as_of"] = "2026-02-01T00:00:00"
    path = _write(tmp_path, rows)

    with pytest.raises(FinanceBenchFormatError) as error:
        load_financebench(path)

    assert "as_of" in str(error.value)


def test_missing_gold_is_refused(tmp_path: Path) -> None:
    rows = _dataset(1)
    del rows[0]["gold"]
    path = _write(tmp_path, rows)

    with pytest.raises(FinanceBenchFormatError) as error:
        load_financebench(path)

    assert "gold" in str(error.value)


def test_limit_must_be_positive(tmp_path: Path) -> None:
    path = _write(tmp_path, _dataset(2))

    with pytest.raises(FinanceBenchError):
        load_financebench(path, limit=0)


# --- scoring -------------------------------------------------------------


def test_gold_arm_scores_one_on_the_committed_fixture() -> None:
    items = load_financebench(MINI)

    report = run_arm(items, arm="gold", limit=50, dataset=str(MINI))

    assert report["n"] == len(items) == 3
    assert report["correct"] == 3
    assert report["accuracy"] == 1.0
    assert report["id_list"] == ["syn-001", "syn-002", "syn-003"]


def test_a_wrong_answer_scores_zero() -> None:
    items = [_item("a", gold="1.2")]

    result = score(items, {"a": "9.9"})

    assert result["correct"] == 0
    assert result["accuracy"] == 0.0


def test_numeric_tolerance_is_one_in_a_million() -> None:
    items = [_item("a", gold="1.2")]

    inside = score(items, {"a": "1.2000001"})
    outside = score(items, {"a": "1.201"})

    assert inside["correct"] == 1
    assert outside["correct"] == 0


def test_numeric_comparison_handles_different_notations() -> None:
    items = [_item("a", gold="120.50")]

    assert score(items, {"a": 120.5})["correct"] == 1
    assert score(items, {"a": "120.500000"})["correct"] == 1


def test_case_and_whitespace_are_normalised() -> None:
    items = [_item("a", gold="Higher")]

    assert score(items, {"a": "  higher \t"})["correct"] == 1
    assert score(items, {"a": "HIGHER"})["correct"] == 1


def test_a_non_numeric_answer_never_matches_a_number() -> None:
    items = [_item("a", gold=4)]

    assert score(items, {"a": "4"})["correct"] == 1
    assert score(items, {"a": "Higher"})["correct"] == 0


def test_missing_answer_counts_as_incorrect() -> None:
    items = [_item("a"), _item("b")]

    result = score(items, {"a": "1.2"})

    assert (result["n"], result["correct"], result["accuracy"]) == (2, 1, 0.5)


def test_id_list_is_sorted_for_comparable_subsets() -> None:
    items = [_item("b"), _item("a")]

    result = score(items, {})

    assert result["id_list"] == ["a", "b"]


def test_scoring_nothing_is_an_error() -> None:
    with pytest.raises(FinanceBenchError):
        score([], {})

    with pytest.raises(FinanceBenchError):
        run_arm([], arm="gold", limit=50, dataset="x")


def test_the_baseline_arm_is_the_subset_majority_answer() -> None:
    items = [_item("a", gold="Higher"), _item("b", gold="Higher"), _item("c", gold="Lower")]

    baseline = majority_baseline(items)
    report = run_arm(items, arm="baseline", limit=50, dataset="x")

    assert baseline == {"a": "Higher", "b": "Higher", "c": "Higher"}
    assert report["correct"] == 2
    assert report["accuracy"] == pytest.approx(2 / 3)


def test_unknown_arm_is_refused() -> None:
    with pytest.raises(FinanceBenchError) as error:
        run_arm([_item("a")], arm="magic", limit=50, dataset="x")

    assert "gold" in str(error.value) and "baseline" in str(error.value)


# --- CLI -----------------------------------------------------------------


def test_cli_report_carries_the_required_fields() -> None:
    result = runner.invoke(
        app, ["eval", "financebench", "--dataset", str(MINI), "--json"]
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    for key in ("n", "correct", "accuracy", "arm", "limit", "id_list"):
        assert key in report, key
    assert report["arm"] == "gold"
    assert report["limit"] == 50
    assert report["accuracy"] == 1.0


def test_cli_output_is_byte_identical_across_runs() -> None:
    first = runner.invoke(app, ["eval", "financebench", "--dataset", str(MINI), "--json"])
    second = runner.invoke(app, ["eval", "financebench", "--dataset", str(MINI), "--json"])

    assert first.exit_code == second.exit_code == 0
    assert first.output == second.output


def test_cli_limit_is_echoed_and_truncates() -> None:
    result = runner.invoke(
        app,
        ["eval", "financebench", "--dataset", str(MINI), "--limit", "2", "--json"],
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["limit"] == 2
    assert report["n"] == 2
    assert report["id_list"] == ["syn-001", "syn-002"]


def test_cli_missing_dataset_exits_nonzero_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    result = runner.invoke(
        app, ["eval", "financebench", "--dataset", str(missing), "--json"]
    )

    assert result.exit_code != 0
    assert str(missing) in result.output


def test_cli_rejects_a_zero_limit(tmp_path: Path) -> None:
    path = _write(tmp_path, _dataset(2))

    result = runner.invoke(
        app, ["eval", "financebench", "--dataset", str(path), "--limit", "0", "--json"]
    )

    assert result.exit_code != 0


# --- fixture hygiene -----------------------------------------------------


def test_the_only_committed_financebench_fixture_is_the_synthetic_one() -> None:
    matches = sorted(
        path.name for path in FIXTURES.rglob("*") if "financebench" in path.name.lower()
    )

    assert matches == ["financebench-mini.json"]


def test_the_fixture_carries_no_third_party_question_text() -> None:
    payload = json.loads(MINI.read_text(encoding="utf-8"))
    rows = payload["items"]

    assert rows
    for row in rows:
        assert row["question"].startswith("Synthetic item:")
        assert "source" not in row and "url" not in row


def test_non_finite_numbers_do_not_abort_the_scorer() -> None:
    # Decimal("NaN") parses, and subtracting it raised InvalidOperation — not a
    # FinanceBenchError, so the CLI showed a traceback instead of scoring.
    assert answer_matches("NaN", "NaN") is True
    assert answer_matches(float("nan"), "NaN") is True
    # Non-finite values fall through to the text rule, which is why "inf" and
    # "Infinity" are different strings even though both parse as numbers.
    assert answer_matches(float("inf"), "inf") is True
    assert answer_matches(float("inf"), "Infinity") is False
    assert answer_matches(float("nan"), "1.0") is False


def test_score_survives_nan_parsed_from_a_dataset(tmp_path: Path) -> None:
    dataset = tmp_path / "nan.json"
    dataset.write_text(
        json.dumps(
            [
                {
                    "id": "item-nan",
                    "question": "Synthetic item: what is the value?",
                    "gold": float("nan"),
                    "as_of": "2026-02-01T00:00:00+00:00",
                }
            ]
        ),
        encoding="utf-8",
    )

    items = load_financebench(dataset)
    result = score(items, {items[0].id: "NaN"})

    assert result["n"] == 1
    assert result["correct"] == 1


def test_majority_baseline_of_an_empty_subset_is_a_named_error() -> None:
    with pytest.raises(FinanceBenchError, match="empty"):
        majority_baseline([])


def test_a_directory_is_named_as_a_directory(tmp_path: Path) -> None:
    with pytest.raises(FinanceBenchError) as error:
        load_financebench(tmp_path)

    message = str(error.value)
    assert "directory" in message
    assert "not found" not in message
    assert str(tmp_path) in message
