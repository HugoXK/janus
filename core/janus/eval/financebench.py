"""FinanceBench adapter and the QA scoring rule.

Third-party benchmark content is licensed and is never committed here: the
adapter reads an operator-supplied JSON file, takes the first ``limit`` items in
the file's released order, and scores answers by normalized exact match (with a
small numeric tolerance). The policy is documented in ``docs/EVAL.md``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping

NUMERIC_TOLERANCE = Decimal("1e-6")
DEFAULT_LIMIT = 50
ARMS = ("gold", "baseline")


class FinanceBenchError(RuntimeError):
    """The dataset cannot be used as a benchmark."""


class FinanceBenchFormatError(FinanceBenchError):
    """The dataset is present but not in the documented shape."""


@dataclass(frozen=True)
class BenchmarkItem:
    """One question, the dataset's own answer, and the as-of stamp it carries."""

    id: str
    question: str
    gold: Any
    as_of: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "question": self.question,
            "gold": self.gold,
            "as_of": self.as_of.isoformat(),
        }


def _rows(payload: Any, path: Path) -> list[Any]:
    if isinstance(payload, dict):
        rows = payload.get("items")
        if not isinstance(rows, list):
            raise FinanceBenchFormatError(
                f"dataset {path} must be a JSON list or an object with an 'items' list"
            )
        return rows
    if isinstance(payload, list):
        return payload
    raise FinanceBenchFormatError(
        f"dataset {path} must be a JSON list or an object with an 'items' list"
    )


def _aware(value: Any, name: str, path: Path, index: int) -> datetime:
    if not isinstance(value, str):
        raise FinanceBenchFormatError(
            f"item {index} in {path}: {name} must be an ISO-8601 string"
        )
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise FinanceBenchFormatError(
            f"item {index} in {path}: {name} is not a valid ISO-8601 timestamp: {value!r}"
        ) from None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise FinanceBenchFormatError(
            f"item {index} in {path}: {name} must be timezone-aware"
        )
    return stamp


def _text(row: Mapping[str, Any], name: str, path: Path, index: int) -> str:
    value = row.get(name)
    if not isinstance(value, str) or not value.strip():
        raise FinanceBenchFormatError(
            f"item {index} in {path}: {name} must be a non-empty string"
        )
    return value.strip()


def _gold(row: Mapping[str, Any], path: Path, index: int) -> Any:
    value = row.get("gold")
    if value is None or isinstance(value, bool):
        raise FinanceBenchFormatError(
            f"item {index} in {path}: gold must be a string or a number"
        )
    if not isinstance(value, (str, int, float)):
        raise FinanceBenchFormatError(
            f"item {index} in {path}: gold must be a string or a number"
        )
    return value


def load_financebench(path: Path, *, limit: int = DEFAULT_LIMIT) -> list[BenchmarkItem]:
    """First ``limit`` items of an operator-supplied dataset, in released order."""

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
    seen: set[str] = set()
    for index, row in enumerate(_rows(payload, path)):
        if not isinstance(row, dict):
            raise FinanceBenchFormatError(
                f"item {index} in {path} must be a JSON object"
            )
        # id uniqueness is a property of the file, not of the scored subset:
        # scan every row so the same file is accepted or refused regardless of
        # --limit. The remaining fields are built only for scored items.
        item_id = _text(row, "id", path, index)
        if item_id in seen:
            raise FinanceBenchFormatError(f"duplicate item id in {path}: {item_id!r}")
        seen.add(item_id)
        if len(items) == limit:
            continue
        items.append(
            BenchmarkItem(
                id=item_id,
                question=_text(row, "question", path, index),
                gold=_gold(row, path, index),
                as_of=_aware(row.get("as_of"), "as_of", path, index),
            )
        )

    if not items:
        raise FinanceBenchError(f"dataset has no items: {path}")
    return items


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    # Decimal("NaN") and Decimal("Infinity") parse, and subtracting either
    # raises InvalidOperation from the comparison below — an exception that is
    # not a FinanceBenchError, so a stray NaN in a dataset aborted the run
    # instead of scoring that item. Falling back to the text rule keeps the
    # scorer total.
    if not parsed.is_finite():
        return None
    return parsed


def normalize_answer(value: Any) -> str:
    """Collapse whitespace and casefold: the documented text normalisation."""

    return " ".join(str(value).split()).casefold()


def answer_matches(gold: Any, answer: Any) -> bool:
    """Normalized exact match, numeric answers within ``NUMERIC_TOLERANCE``."""

    if answer is None:
        return False
    gold_number, answer_number = _decimal(gold), _decimal(answer)
    if gold_number is not None and answer_number is not None:
        return abs(gold_number - answer_number) <= NUMERIC_TOLERANCE
    return normalize_answer(gold) == normalize_answer(answer)


def score(
    items: Iterable[BenchmarkItem], answers: Mapping[str, Any]
) -> dict[str, Any]:
    """Score ``answers`` (id -> answer) over ``items``; missing answers are wrong."""

    rows = list(items)
    if not rows:
        raise FinanceBenchError("cannot score an empty subset")
    correct = sum(
        1 for item in rows if item.id in answers and answer_matches(item.gold, answers[item.id])
    )
    return {
        "n": len(rows),
        "correct": correct,
        "accuracy": correct / len(rows),
        "id_list": sorted(item.id for item in rows),
    }


def majority_baseline(items: Iterable[BenchmarkItem]) -> dict[str, Any]:
    """The subset's most common gold answer, applied to every item.

    Ties go to the lexicographically smallest normalised answer, so the arm is
    deterministic and does not depend on file order.
    """

    rows = list(items)
    if not rows:
        raise FinanceBenchError("cannot choose a baseline for an empty subset")
    counts: dict[str, int] = {}
    values: dict[str, Any] = {}
    for item in rows:
        key = normalize_answer(item.gold)
        counts[key] = counts.get(key, 0) + 1
        values.setdefault(key, item.gold)
    winner = sorted(counts, key=lambda key: (-counts[key], key))[0]
    return {item.id: values[winner] for item in rows}


def run_arm(
    items: Iterable[BenchmarkItem], *, arm: str, limit: int, dataset: str
) -> dict[str, Any]:
    """Build one report: the arm name, the sample, and the scored subset."""

    rows = list(items)
    if not rows:
        raise FinanceBenchError("cannot score an empty subset")
    if arm == "gold":
        answers: Mapping[str, Any] = {item.id: item.gold for item in rows}
    elif arm == "baseline":
        answers = majority_baseline(rows)
    else:
        raise FinanceBenchError(
            f"unknown arm {arm!r}: choose one of {', '.join(ARMS)}"
        )
    result = score(rows, answers)
    return {"dataset": dataset, "arm": arm, "limit": limit, **result}
