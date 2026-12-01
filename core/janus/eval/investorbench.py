"""InvestorBench adapter: the shared QA policy, with stated id and gold rules.

InvestorBench content is operator-supplied and never committed. The adapter
reads the same JSON shape as FinanceBench (a list of items or an object with an
``items`` list), takes the first ``limit`` items in released order, and scores
through the scorer #49 ships. One dataset policy, not two.

Two things are stated rather than assumed:

- **Answer type.** The shared rule compares strings and numbers. Items whose
  gold is a JSON array, object, boolean or null cannot be expressed, so they are
  excluded by ``EXCLUDED_ANSWER_TYPES`` — imported from the FinBen adapter, not
  restated — and counted in the report's ``excluded`` field.
- **Identity.** The card assumes stable ids, but a released file may omit them.
  A missing id is derived from position (``investorbench-0000`` …) so the subset
  stays auditable; ``derived_ids`` counts them and ``docs/EVAL.md`` says so.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .financebench import (
    DEFAULT_LIMIT,
    BenchmarkItem,
    FinanceBenchError,
    FinanceBenchFormatError,
    _aware,
    _rows,
    _text,
    run_arm as _run_arm,
    score,
)
from .finben import EXCLUDED_ANSWER_TYPES, _scalar_gold

__all__ = [
    "EXCLUDED_ANSWER_TYPES",
    "evaluate",
    "load_investorbench",
    "run_arm",
    "score",
]


def _derived_id(index: int) -> str:
    return f"investorbench-{index:04d}"


def _item_id(row: dict[str, Any], index: int) -> tuple[str, bool]:
    """The item's own id, or a positional one the report can name as derived."""

    value = row.get("id")
    if isinstance(value, str) and value.strip():
        return value.strip(), False
    if value is not None and not isinstance(value, str):
        raise FinanceBenchFormatError(
            f"item {index} in the dataset must have a string id when it has one"
        )
    return _derived_id(index), True


def load_investorbench(
    path: Path, *, limit: int = DEFAULT_LIMIT
) -> tuple[list[BenchmarkItem], int, int]:
    """The first ``limit`` items in released order, plus the two counts."""

    if limit < 1:
        raise FinanceBenchError("limit must be a positive integer")
    path = Path(path)
    if path.is_dir():
        raise FinanceBenchError(
            f"dataset path is a directory, expected a JSON file: {path}"
        )
    if not path.is_file():
        raise FinanceBenchError(f"dataset not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FinanceBenchFormatError(f"dataset {path} is not valid JSON: {exc}") from None

    items: list[BenchmarkItem] = []
    excluded = 0
    derived = 0
    seen: set[str] = set()
    for index, row in enumerate(_rows(payload, path)):
        if not isinstance(row, dict):
            raise FinanceBenchFormatError(
                f"item {index} in {path} must be a JSON object"
            )
        item_id, was_derived = _item_id(row, index)
        if item_id in seen:
            raise FinanceBenchFormatError(f"duplicate item id in {path}: {item_id!r}")
        seen.add(item_id)
        if index >= limit:
            continue
        question = _text(row, "question", path, index)
        as_of = _aware(row.get("as_of"), "as_of", path, index)
        if "gold" not in row:
            raise FinanceBenchFormatError(f"item {index} in {path}: gold must be present")
        gold, supported = _scalar_gold(row)
        if not supported:
            excluded += 1
            continue
        if was_derived:
            derived += 1
        items.append(
            BenchmarkItem(id=item_id, question=question, gold=gold, as_of=as_of)
        )

    if not items:
        raise FinanceBenchError(
            f"dataset has no scorable items after excluding "
            f"{', '.join(EXCLUDED_ANSWER_TYPES)}: {path}"
        )
    return items, excluded, derived


def run_arm(
    items: list[BenchmarkItem],
    *,
    arm: str,
    limit: int,
    dataset: str,
    excluded: int,
    derived_ids: int,
) -> dict[str, Any]:
    """Score one arm through FinanceBench's implementation and add the counts."""

    report = _run_arm(items, arm=arm, limit=limit, dataset=dataset)
    report["excluded"] = excluded
    report["derived_ids"] = derived_ids
    return report


def evaluate(
    path: Path, *, arm: str = "gold", limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Load ``path`` and score one arm: the adapter's single entry point."""

    items, excluded, derived = load_investorbench(path, limit=limit)
    return run_arm(
        items,
        arm=arm,
        limit=limit,
        dataset=str(path),
        excluded=excluded,
        derived_ids=derived,
    )
