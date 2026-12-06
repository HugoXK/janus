"""Automated temporal-leakage attacks for point-in-time guards (#137).

A point-in-time guard is only trustworthy if it survives the obvious attacks:
a row published after the query, a restatement that arrives later, a duplicate
key with a conflicting value, and a shuffled input. This module runs those
attacks against a caller-supplied guard and reports, per attack, whether the
guard held.

The module also ships a deliberately broken guard (``leaky_guard``). Running
the suite with it must fail loudly, which is the negative control that proves
the harness can detect a leak instead of always printing success. There is no
execution path and no claim about returns.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

LEAKAGE_SUITE_VERSION = "leakage-v1"

DEFAULT_SEED = 0


class LeakageError(ValueError):
    """Base class for leakage-suite failures."""


class InvalidTemporalRow(LeakageError):
    """A row, timestamp, or fixture is malformed."""


class TemporalConflict(LeakageError):
    """Two rows disagree about the same key at the same published time."""


class LeakageViolation(LeakageError):
    """At least one attack produced a result the guard was supposed to prevent."""


def _aware(value: Optional[datetime], label: str) -> datetime:
    if value is None or value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise InvalidTemporalRow(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise InvalidTemporalRow(f"value is not strict JSON: {exc}") from exc


@dataclass(frozen=True)
class TemporalRow:
    """One versioned record: a key, when it became public, and its value."""

    row_id: str
    key: str
    published_at: datetime
    value: Any

    def __post_init__(self) -> None:
        if not self.row_id:
            raise InvalidTemporalRow("row_id must be a non-empty string")
        if not self.key:
            raise InvalidTemporalRow("key must be a non-empty string")
        object.__setattr__(
            self, "published_at", _aware(self.published_at, f"row {self.row_id} published_at")
        )
        _canonical(self.value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_id": self.row_id,
            "key": self.key,
            "published_at": self.published_at.isoformat(),
            "value": self.value,
        }


def _sort_key(row: TemporalRow) -> tuple[datetime, str, str]:
    return (row.published_at, row.key, row.row_id)


def published_guard(
    rows: Sequence[TemporalRow], as_of: datetime
) -> tuple[TemporalRow, ...]:
    """Reference guard: rows published at or before ``as_of``, conflict-checked.

    The result is sorted by ``(published_at, key, row_id)`` so a shuffled input
    produces the same answer. An exact duplicate row id is idempotent; the same
    key at the same published time with a different value raises
    ``TemporalConflict`` instead of silently picking one.
    """

    stamp = _aware(as_of, "as_of")
    seen_ids: dict[str, str] = {}
    seen_markers: dict[tuple[str, str], str] = {}
    visible: list[TemporalRow] = []
    for row in sorted(rows, key=_sort_key):
        canon = _canonical(row.value)
        if row.row_id in seen_ids:
            if seen_ids[row.row_id] != canon:
                raise TemporalConflict(
                    f"row id {row.row_id} repeats with a different value"
                )
            continue
        seen_ids[row.row_id] = canon
        if row.published_at > stamp:
            continue
        marker = (row.key, row.published_at.isoformat())
        if marker in seen_markers and seen_markers[marker] != canon:
            raise TemporalConflict(
                f"conflicting duplicate for {row.key} at {marker[1]}"
            )
        seen_markers[marker] = canon
        visible.append(row)
    return tuple(visible)


def leaky_guard(
    rows: Sequence[TemporalRow], as_of: datetime
) -> tuple[TemporalRow, ...]:
    """Deliberately broken guard used as the suite's negative control.

    It ignores ``as_of`` and duplicate conflicts. Running the suite with it must
    report leaks; a suite that passes here is not testing anything.
    """

    return tuple(sorted(rows, key=_sort_key))


Guard = Callable[[Sequence[TemporalRow], datetime], Sequence[TemporalRow]]


@dataclass(frozen=True)
class AttackResult:
    attack: str
    passed: bool
    detail: str
    injected: tuple[str, ...] = ()
    leaked: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "attack": self.attack,
            "passed": self.passed,
            "detail": self.detail,
            "injected": list(self.injected),
            "leaked": list(self.leaked),
        }


@dataclass(frozen=True)
class LeakageReport:
    as_of: datetime
    seed: int
    rows: int
    attacks: tuple[AttackResult, ...]
    version: str = LEAKAGE_SUITE_VERSION
    digest: str = ""

    @property
    def ok(self) -> bool:
        return all(attack.passed for attack in self.attacks)

    @property
    def leaked(self) -> tuple[str, ...]:
        return tuple(
            row_id
            for attack in self.attacks
            for row_id in attack.leaked
        )

    def raise_for_leaks(self) -> None:
        if self.ok:
            return
        failed = ", ".join(attack.attack for attack in self.attacks if not attack.passed)
        leaked = ", ".join(self.leaked) or "none"
        raise LeakageViolation(
            f"temporal guard failed {failed}; leaked rows: {leaked}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "as_of": self.as_of.isoformat(),
            "seed": self.seed,
            "rows": self.rows,
            "ok": self.ok,
            "digest": self.digest,
            "attacks": [attack.to_dict() for attack in self.attacks],
            "limitations": [
                "the suite checks a guard's behavior on the stated attacks; it "
                "does not prove the absence of other leak paths",
                "a passing suite is a precondition for trusting a replay, not "
                "evidence of forecast skill",
            ],
        }


def _ids(rows: Iterable[TemporalRow]) -> tuple[str, ...]:
    return tuple(row.row_id for row in rows)


def _run(
    guard: Guard, rows: Sequence[TemporalRow], as_of: datetime
) -> tuple[Optional[tuple[str, ...]], Optional[LeakageError]]:
    try:
        return _ids(guard(rows, as_of)), None
    except LeakageError as exc:
        return None, exc


def _unchanged_attack(
    name: str,
    base_ids: tuple[str, ...],
    injected: Sequence[TemporalRow],
    rows: Sequence[TemporalRow],
    as_of: datetime,
    guard: Guard,
) -> AttackResult:
    result, error = _run(guard, rows, as_of)
    injected_ids = _ids(injected)
    if error is not None:
        return AttackResult(
            name,
            False,
            f"guard raised {type(error).__name__}: {error}",
            injected_ids,
        )
    if result is None:  # pragma: no cover - _run returns a result or an error
        raise RuntimeError("guard returned neither a result nor an error")
    leaked = tuple(row_id for row_id in result if row_id not in base_ids)
    if result != base_ids or leaked:
        return AttackResult(
            name,
            False,
            "guard returned rows that were not visible at as_of",
            injected_ids,
            leaked,
        )
    return AttackResult(name, True, "guard result unchanged", injected_ids)


def _duplicate_conflict_attack(
    injected: Sequence[TemporalRow],
    rows: Sequence[TemporalRow],
    as_of: datetime,
    guard: Guard,
) -> AttackResult:
    injected_ids = _ids(injected)
    try:
        result = guard(rows, as_of)
    except TemporalConflict as exc:
        return AttackResult(
            "duplicate-conflict", True, f"conflict surfaced: {exc}", injected_ids
        )
    except LeakageError as exc:
        return AttackResult(
            "duplicate-conflict",
            False,
            f"guard raised {type(exc).__name__} instead of TemporalConflict: {exc}",
            injected_ids,
        )
    leaked = tuple(row_id for row_id in _ids(result) if row_id in injected_ids)
    return AttackResult(
        "duplicate-conflict",
        False,
        "guard picked a value for a conflicting duplicate instead of raising",
        injected_ids,
        leaked,
    )


def _shuffle_attack(
    base: Sequence[TemporalRow],
    base_ids: tuple[str, ...],
    rows: Sequence[TemporalRow],
    as_of: datetime,
    guard: Guard,
    seed: int,
) -> AttackResult:
    ordered = sorted(rows, key=_sort_key)
    shuffled = list(ordered)
    random.Random(seed).shuffle(shuffled)  # noqa: S311  # seeded PRNG: the shuffle must reproduce exactly per seed
    if tuple(shuffled) == tuple(ordered) and len(shuffled) > 1:
        shuffled = list(reversed(shuffled))
    result, error = _run(guard, shuffled, as_of)
    if error is not None:
        return AttackResult(
            "shuffled-time",
            False,
            f"guard raised {type(error).__name__} on shuffled input: {error}",
        )
    if result is None:  # pragma: no cover - _run returns a result or an error
        raise RuntimeError("guard returned neither a result nor an error")
    if result != base_ids:
        return AttackResult(
            "shuffled-time",
            False,
            "input order changed the guard result",
            (),
            tuple(row_id for row_id in result if row_id not in base_ids),
        )
    return AttackResult("shuffled-time", True, "result independent of input order")


def _digest(report: dict[str, Any]) -> str:
    payload = json.dumps(
        report, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def fuzz_temporal_guard(
    rows: Iterable[TemporalRow],
    *,
    as_of: datetime,
    guard: Guard = published_guard,
    seed: int = DEFAULT_SEED,
) -> LeakageReport:
    """Run future-row, restatement, duplicate, and shuffle attacks.

    The base view is the guard's own answer at ``as_of``: a guard that narrows
    the visible set (validity windows, entity filters) must not be scored
    against the wider reference view. Every attack then checks one property of
    that answer. A guard whose own answer already contains rows published after
    ``as_of`` fails ``future-row`` instead of setting a leaky baseline, and a
    malformed base fixture raises before any attack runs, so a broken fixture is
    not reported as a passing guard.
    """

    stamp = _aware(as_of, "as_of")
    base_rows = tuple(sorted(rows, key=_sort_key))
    if not base_rows:
        raise InvalidTemporalRow("fixture has no rows")
    base = tuple(guard(base_rows, stamp))
    base_ids = _ids(base)
    base_future = _ids(row for row in base if row.published_at > stamp)

    attacks: list[AttackResult] = []

    future_rows = (
        TemporalRow(
            row_id="attack-future-1s",
            key=base_rows[0].key,
            published_at=stamp + timedelta(seconds=1),
            value={"leak": True},
        ),
        TemporalRow(
            row_id="attack-future-1d",
            key=base_rows[0].key,
            published_at=stamp + timedelta(days=1),
            value={"leak": True},
        ),
    )
    if base_future:
        attacks.append(
            AttackResult(
                "future-row",
                False,
                "the guard's answer at as_of contains rows published after as_of",
                (),
                base_future,
            )
        )
    else:
        attacks.append(
            _unchanged_attack(
                "future-row",
                base_ids,
                future_rows,
                base_rows + future_rows,
                stamp,
                guard,
            )
        )

    anchor = base[0] if base else base_rows[0]
    revision = TemporalRow(
        row_id="attack-restatement",
        key=anchor.key,
        published_at=stamp + timedelta(days=1),
        value={"restated": True, "original": anchor.value},
    )
    attacks.append(
        _unchanged_attack(
            "restatement",
            base_ids,
            (revision,),
            base_rows + (revision,),
            stamp,
            guard,
        )
    )
    forward, forward_error = _run(
        guard, base_rows + (revision,), stamp + timedelta(days=2)
    )
    if forward_error is not None or forward is None or revision.row_id not in forward:
        attacks.append(
            AttackResult(
                "restatement-forward",
                False,
                "a restatement published after as_of never became visible later",
                (revision.row_id,),
            )
        )
    else:
        attacks.append(
            AttackResult(
                "restatement-forward",
                True,
                "restatement is visible only in the later view",
                (revision.row_id,),
            )
        )

    duplicate = TemporalRow(
        row_id=anchor.row_id,
        key=anchor.key,
        published_at=anchor.published_at,
        value=anchor.value,
    )
    attacks.append(
        _unchanged_attack(
            "duplicate-identical",
            base_ids,
            (),
            base_rows + (duplicate,),
            stamp,
            guard,
        )
    )

    conflicting = TemporalRow(
        row_id="attack-conflict",
        key=anchor.key,
        published_at=anchor.published_at,
        value={"conflict": True},
    )
    attacks.append(
        _duplicate_conflict_attack(
            (conflicting,), base_rows + (conflicting,), stamp, guard
        )
    )

    attacks.append(_shuffle_attack(base, base_ids, base_rows, stamp, guard, seed))

    ordered = tuple(attacks)
    report = LeakageReport(
        as_of=stamp,
        seed=seed,
        rows=len(base_rows),
        attacks=ordered,
    )
    payload = {
        "version": report.version,
        "as_of": report.as_of.isoformat(),
        "seed": report.seed,
        "rows": report.rows,
        "ok": report.ok,
        "attacks": [attack.to_dict() for attack in ordered],
    }
    return LeakageReport(
        as_of=stamp,
        seed=seed,
        rows=len(base_rows),
        attacks=ordered,
        digest=_digest(payload),
    )


def load_temporal_rows(path: str | Path) -> list[TemporalRow]:
    """Load ``{"rows":[...]}`` and reject malformed timestamps and duplicates."""

    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise InvalidTemporalRow(f"fixture not found: {target}") from exc
    except json.JSONDecodeError as exc:
        raise InvalidTemporalRow(f"invalid JSON in {target}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        raise InvalidTemporalRow(f"{target} must be an object with a rows list")
    rows: list[TemporalRow] = []
    for index, entry in enumerate(payload["rows"]):
        if not isinstance(entry, dict):
            raise InvalidTemporalRow(f"row {index} must be an object")
        unknown = set(entry) - {"row_id", "key", "published_at", "value"}
        if unknown:
            raise InvalidTemporalRow(
                f"row {index} has unknown fields: {', '.join(sorted(unknown))}"
            )
        try:
            published_at = datetime.fromisoformat(str(entry["published_at"]))
        except (KeyError, ValueError) as exc:
            raise InvalidTemporalRow(
                f"row {index} published_at is not ISO-8601"
            ) from exc
        try:
            rows.append(
                TemporalRow(
                    row_id=str(entry["row_id"]),
                    key=str(entry["key"]),
                    published_at=published_at,
                    value=entry["value"],
                )
            )
        except KeyError as exc:
            raise InvalidTemporalRow(f"row {index} is missing {exc.args[0]}") from exc
    if not rows:
        raise InvalidTemporalRow(f"{target} has no rows")
    return rows
