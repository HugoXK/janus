"""StockBench adapter: the harness constant, the loader, and one report.

StockBench content is third-party licensed data and is never committed. The
adapter reads the same operator-supplied JSON shape as FinanceBench (a list of
items or an object with an ``items`` list) and scores through the scorer #49
ships: it does not re-implement matching or the subset rule.

``HARNESS`` is the single source of truth for which scorer these items feed. It
is a module constant rather than a paragraph in a PR body so that a test, the
report, and ``docs/EVAL.md`` can all be held to the same value.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .financebench import (
    BenchmarkItem,
    FinanceBenchError,
    FinanceBenchFormatError,
    _aware,
    _gold,
    _rows,
    _text,
    majority_baseline,
    score,
)

HARNESS = "qa"
"""The scorer these items belong to. See ``docs/EVAL.md`` for the reason."""

HARNESSES = ("qa", "beliefbench")
DEFAULT_LIMIT = 50
ARMS = ("gold", "baseline")


def load_stockbench(
    path: Path, *, limit: int = DEFAULT_LIMIT
) -> tuple[list[BenchmarkItem], list[str]]:
    """The first ``limit`` items in released order, plus the ids left out.

    The shape and the validation messages are FinanceBench's own: the helpers
    are imported from :mod:`janus.eval.financebench`, so a change to the
    documented shape cannot drift between the two adapters. The tail is kept
    rather than trimmed because the report has to name the rows the subset rule
    excluded, and a truncated load could not.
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
    excluded: list[str] = []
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
        item = BenchmarkItem(
            id=item_id,
            question=_text(row, "question", path, index),
            gold=_gold(row, path, index),
            as_of=_aware(row.get("as_of"), "as_of", path, index),
        )
        if len(items) < limit:
            items.append(item)
        else:
            excluded.append(item.id)

    if not items:
        raise FinanceBenchError(f"dataset has no items: {path}")
    return items, sorted(excluded)


def run_arm(
    items: list[BenchmarkItem],
    *,
    arm: str,
    limit: int,
    dataset: str,
    excluded: list[str],
) -> dict[str, Any]:
    """Score one arm over ``items``; ``HARNESS`` must be implemented here.

    The constant is the contract: a value this adapter cannot score raises
    instead of falling through to a default, so a flip cannot ship silently.
    """

    if HARNESS not in HARNESSES:
        raise FinanceBenchError(
            f"HARNESS={HARNESS!r} is not one of HARNESSES {HARNESSES}; "
            "the value has to name a harness the dataset vocabulary admits"
        )
    if HARNESS != "qa":
        raise FinanceBenchError(
            f"HARNESS={HARNESS!r} is not implemented in this adapter; implement "
            "its scorer or keep the value this module scores"
        )
    rows = list(items)
    if not rows:
        raise FinanceBenchError("cannot score an empty subset")
    if arm == "gold":
        answers: Mapping[str, Any] = {item.id: item.gold for item in rows}
    elif arm == "baseline":
        answers = majority_baseline(rows)
    else:
        raise FinanceBenchError(f"unknown arm {arm!r}: choose one of {', '.join(ARMS)}")
    result = score(rows, answers)
    return {
        "dataset": dataset,
        "harness": HARNESS,
        "arm": arm,
        "limit": limit,
        "excluded": list(excluded),
        **result,
    }


def evaluate(
    path: Path, *, arm: str = "gold", limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Load ``path`` and score one arm: the adapter's single entry point."""

    items, excluded = load_stockbench(path, limit=limit)
    return run_arm(
        items, arm=arm, limit=limit, dataset=str(path), excluded=excluded
    )
