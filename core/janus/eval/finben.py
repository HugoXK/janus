"""FinBen adapter: the shared subset/scoring policy with a stated exclusion.

FinBen content is third-party licensed data and is never committed. The adapter
reads the same operator-supplied JSON shape as FinanceBench (a list of items or
an object with an ``items`` list), takes the first ``limit`` items in released
order, and scores through the scorer #49 ships. It does not re-implement
matching or the subset rule.

The one difference is the answer type. FinBen carries answer values that the
normalized exact-match rule cannot express — JSON arrays, objects, booleans and
null. Those items are excluded from scoring and counted in the report's
``excluded`` field; the rule is stated in ``docs/EVAL.md`` and a test holds the
two together, because a silent drop would be the cherry-pick the card forbids.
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

#: Released-order items whose gold is one of these shapes. The names are the
#: JSON type names the docs use; an item with any other non-scalar is refused
#: rather than silently excluded.
EXCLUDED_ANSWER_TYPES = ("array", "object", "boolean", "null")

__all__ = [
    "EXCLUDED_ANSWER_TYPES",
    "evaluate",
    "load_finben",
    "run_arm",
    "score",
]


def _scalar_gold(row: dict[str, Any]) -> tuple[Any, bool]:
    """Return ``(gold, supported)`` for one item.

    Strings and numbers are what the shared rule can compare. A JSON array or
    object is the multi-turn/structured case this adapter excludes by rule;
    booleans and null are not numbers in the QA sense and cannot be expressed
    either. Every exclusion is counted, never silent.
    """

    value = row.get("gold")
    if isinstance(value, bool) or value is None:
        return value, False
    if isinstance(value, (str, int, float)):
        return value, True
    if isinstance(value, (list, dict)):
        return value, False
    return value, False


def load_finben(
    path: Path, *, limit: int = DEFAULT_LIMIT
) -> tuple[list[BenchmarkItem], int]:
    """The first ``limit`` items in released order, plus the excluded count.

    ``id`` uniqueness is a property of the whole file, as in FinanceBench: the
    tail is scanned for ids even though only the first ``limit`` items are
    scored, so a duplicate after the cut still fails the run.
    """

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
    seen: set[str] = set()
    for index, row in enumerate(_rows(payload, path)):
        if not isinstance(row, dict):
            raise FinanceBenchFormatError(
                f"item {index} in {path} must be a JSON object"
            )
        item_id = _text(row, "id", path, index)
        if item_id in seen:
            raise FinanceBenchFormatError(f"duplicate item id in {path}: {item_id!r}")
        seen.add(item_id)
        if index >= limit:
            continue
        question = _text(row, "question", path, index)
        as_of = _aware(row.get("as_of"), "as_of", path, index)
        if "gold" not in row:
            raise FinanceBenchFormatError(
                f"item {index} in {path}: gold must be present"
            )
        gold, supported = _scalar_gold(row)
        if not supported:
            excluded += 1
            continue
        items.append(
            BenchmarkItem(
                id=item_id,
                question=question,
                gold=gold,
                as_of=as_of,
            )
        )

    if not items:
        raise FinanceBenchError(
            f"dataset has no scorable items after excluding "
            f"{', '.join(EXCLUDED_ANSWER_TYPES)}: {path}"
        )
    return items, excluded


def run_arm(
    items: list[BenchmarkItem],
    *,
    arm: str,
    limit: int,
    dataset: str,
    excluded: int,
) -> dict[str, Any]:
    """Score one arm through FinanceBench's implementation and add the count."""

    report = _run_arm(items, arm=arm, limit=limit, dataset=dataset)
    report["excluded"] = excluded
    return report


def evaluate(
    path: Path, *, arm: str = "gold", limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Load ``path`` and score one arm: the adapter's single entry point."""

    items, excluded = load_finben(path, limit=limit)
    return run_arm(
        items, arm=arm, limit=limit, dataset=str(path), excluded=excluded
    )
