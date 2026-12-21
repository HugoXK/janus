"""Scheduled retention: a validated schedule file and one run entry point.

The repository ships no daemon. ``config/schedule.toml`` records the local time
and zone at which an outside scheduler should call ``janus retention run``, and
that call does exactly one thing: apply the policy with ``as_of`` pinned to the
run instant, log the outcome as a single ``retention_run`` line, and exit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - optional fallback
        tomllib = None  # type: ignore[assignment]

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..logging import log_event
from .models import Observation, ObservationKind
from .retention import (
    RetentionPolicy,
    RetentionResult,
    RetentionRule,
    RetentionSkip,
    apply_retention,
)
from .store import JanusStore

DEFAULT_SCHEDULE_PATH = Path("config/schedule.toml")

_AT_RE = re.compile(r"^(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)\Z")
_RULE_KEYS = {"source", "kind", "days"}
_SCHEDULE_KEYS = {"at", "timezone", "default_days", "rules"}
_AUDIT_SCHEDULE_KEYS = {"at", "timezone", "out", "key_id"}
_KINDS = {member.value for member in ObservationKind}


class RetentionScheduleError(ValueError):
    """The schedule file or the policy it describes cannot be run."""


@dataclass(frozen=True)
class RetentionSchedule:
    """A wall-clock maintenance time plus the policy to apply at it."""

    at: str
    timezone: str
    rules: tuple[RetentionRule, ...] = ()
    default_max_age_days: Optional[int] = None
    source: Optional[str] = None

    def __post_init__(self) -> None:
        if not _AT_RE.match(str(self.at)):
            raise RetentionScheduleError(
                f"retention.at must be HH:MM in 24-hour form, got {self.at!r}"
            )
        if not str(self.timezone).strip():
            raise RetentionScheduleError("retention.timezone must not be empty")
        try:
            ZoneInfo(str(self.timezone))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise RetentionScheduleError(
                f"unknown retention.timezone {self.timezone!r}: {exc}"
            ) from exc
        days = self.default_max_age_days
        if days is not None:
            if isinstance(days, bool) or not isinstance(days, int):
                raise RetentionScheduleError(
                    "retention.default_days must be an integer number of days, "
                    f"got {days!r}"
                )
            if days < 0:
                raise RetentionScheduleError(
                    "retention.default_days must be non-negative, "
                    f"got {days}"
                )

    @property
    def hour(self) -> int:
        return int(self.at.split(":", 1)[0])

    @property
    def minute(self) -> int:
        return int(self.at.split(":", 1)[1])

    def policy(self) -> RetentionPolicy:
        return RetentionPolicy(
            rules=self.rules,
            default_max_age_days=self.default_max_age_days,
        )

    def summary(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "timezone": self.timezone,
            "rules": [rule.to_dict() for rule in self.rules],
            "default_max_age_days": self.default_max_age_days,
            "source": self.source,
        }


def _rule_from_entry(index: int, entry: Any, origin: str) -> RetentionRule:
    if not isinstance(entry, dict):
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}] must be a table"
        )
    unknown = set(entry) - _RULE_KEYS
    if unknown:
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}] has unknown key(s) "
            f"{', '.join(sorted(unknown))}"
        )
    missing = _RULE_KEYS - set(entry)
    if missing:
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}] is missing "
            f"{', '.join(sorted(missing))}"
        )
    days = entry["days"]
    if not isinstance(days, int) or isinstance(days, bool) or days < 0:
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}].days must be a non-negative "
            f"integer, got {days!r}"
        )
    source = entry["source"]
    if not isinstance(source, str):
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}].source must be a string, "
            f"got {source!r}"
        )
    kind = entry["kind"]
    if not isinstance(kind, str):
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}].kind must be a string, "
            f"got {kind!r}"
        )
    if kind != "*" and kind not in _KINDS:
        raise RetentionScheduleError(
            f"{origin}: retention.rules[{index}].kind must be one of "
            f"{', '.join(sorted(_KINDS))} or '*', got {kind!r}"
        )
    return RetentionRule(source=source, kind=kind, max_age_days=days)


def load_schedule(path: Optional[Path] = None) -> RetentionSchedule:
    """Parse and validate a schedule file; never falls back to a default policy."""

    schedule_path = Path(path) if path is not None else DEFAULT_SCHEDULE_PATH
    origin = str(schedule_path)
    if not schedule_path.exists():
        raise RetentionScheduleError(f"schedule file not found: {origin}")
    if tomllib is None:  # pragma: no cover - only on minimal Python builds
        raise RetentionScheduleError(
            "TOML schedule requires Python 3.11+ or the 'tomli' package"
        )
    with schedule_path.open("rb") as handle:
        try:
            payload = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise RetentionScheduleError(f"{origin}: invalid TOML: {exc}") from exc

    section = payload.get("retention")
    if not isinstance(section, dict):
        raise RetentionScheduleError(f"{origin}: missing [retention] table")
    unknown = set(section) - _SCHEDULE_KEYS
    if unknown:
        raise RetentionScheduleError(
            f"{origin}: [retention] has unknown key(s) {', '.join(sorted(unknown))}"
        )
    for required in ("at", "timezone"):
        if required not in section:
            raise RetentionScheduleError(
                f"{origin}: [retention] is missing {required!r}"
            )

    raw_rules = section.get("rules", [])
    if not isinstance(raw_rules, list):
        raise RetentionScheduleError(f"{origin}: retention.rules must be an array")
    rules = tuple(
        _rule_from_entry(index, entry, origin)
        for index, entry in enumerate(raw_rules)
    )
    default_days = section.get("default_days")
    return RetentionSchedule(
        at=str(section["at"]),
        timezone=str(section["timezone"]),
        rules=rules,
        default_max_age_days=default_days,
        source=origin,
    )


@dataclass(frozen=True)
class AuditCheckpointSchedule:
    """The optional `[audit_checkpoint]` schedule entry.

    The signing key path is deliberately absent: it belongs in ``--key`` or
    ``JANUS_AUDIT_KEY``, never in a file that is copied around with the
    repository.
    """

    at: str
    timezone: str
    out: str
    key_id: str = "local"
    source: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.at, str) or not _AT_RE.match(self.at):
            raise RetentionScheduleError(
                f"audit_checkpoint.at must be HH:MM in 24-hour form, got {self.at!r}"
            )
        if not isinstance(self.timezone, str) or not self.timezone.strip():
            raise RetentionScheduleError(
                "audit_checkpoint.timezone must not be empty"
            )
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise RetentionScheduleError(
                f"unknown audit_checkpoint.timezone {self.timezone!r}: {exc}"
            ) from exc
        if not isinstance(self.out, str) or not self.out.strip():
            raise RetentionScheduleError(
                "audit_checkpoint.out must be a non-empty string"
            )
        if "\x00" in self.out:
            raise RetentionScheduleError(
                "audit_checkpoint.out must not contain a NUL byte"
            )
        if not isinstance(self.key_id, str) or not self.key_id.strip():
            raise RetentionScheduleError(
                "audit_checkpoint.key_id must be a non-empty string"
            )

    @property
    def out_path(self) -> Path:
        """Resolve `out` relative to the schedule file, unless it is absolute."""

        candidate = Path(self.out)
        if candidate.is_absolute():
            return candidate
        base = Path(self.source).parent if self.source else Path(".")
        return base / candidate


def load_audit_checkpoint_schedule(path: Path) -> AuditCheckpointSchedule:
    """Read the optional `[audit_checkpoint]` table without touching retention.

    `load_schedule()` remains strict about `[retention]`; this loader only
    validates the checkpoint table, so the two can share `config/schedule.toml`
    without making either table mandatory for the other entry point.
    """

    schedule_path = Path(path)
    origin = str(schedule_path)
    if not schedule_path.exists():
        raise RetentionScheduleError(f"schedule file not found: {origin}")
    if not schedule_path.is_file():
        raise RetentionScheduleError(
            f"schedule path is not a regular file: {origin}"
        )
    if tomllib is None:  # pragma: no cover - only on minimal Python builds
        raise RetentionScheduleError(
            "TOML schedule requires Python 3.11+ or the 'tomli' package"
        )
    try:
        with schedule_path.open("rb") as handle:
            payload = tomllib.load(handle)
    except OSError as exc:
        raise RetentionScheduleError(
            f"schedule file cannot be read: {origin}: {exc}"
        ) from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise RetentionScheduleError(f"{origin}: invalid TOML: {exc}") from exc
    section = payload.get("audit_checkpoint")
    if not isinstance(section, dict):
        raise RetentionScheduleError(
            f"{origin}: missing [audit_checkpoint] table"
        )
    unknown = set(section) - _AUDIT_SCHEDULE_KEYS
    if unknown:
        raise RetentionScheduleError(
            f"{origin}: [audit_checkpoint] has unknown key(s) "
            f"{', '.join(sorted(unknown))}"
        )
    for required in ("at", "timezone", "out"):
        if required not in section:
            raise RetentionScheduleError(
                f"{origin}: [audit_checkpoint] is missing {required!r}"
            )
    return AuditCheckpointSchedule(
        at=section["at"],
        timezone=section["timezone"],
        out=section["out"],
        key_id=section.get("key_id", "local"),
        source=origin,
    )


def _unmatched(store: JanusStore, policy: RetentionPolicy) -> tuple[RetentionSkip, ...]:
    """Rows the policy cannot age at all: no rule matches and no default is set."""

    rows = store.connection.execute(
        "SELECT id, entity_id, kind, source, published_at FROM observation"
    ).fetchall()
    skips: list[RetentionSkip] = []
    for row in rows:
        observation = Observation(
            id=row["id"],
            entity_id=row["entity_id"],
            kind=row["kind"],
            source=row["source"],
            published_at=datetime.fromisoformat(row["published_at"]),
            value={},
            raw_hash="",
        )
        if policy.max_age_for(observation) is None:
            skips.append(
                RetentionSkip(
                    observation_id=observation.id,
                    entity_id=observation.entity_id,
                    kind=observation.kind.value,
                    source=observation.source,
                    expiration=None,
                )
            )
    return tuple(sorted(skips, key=lambda skip: skip.observation_id))


def run_scheduled_retention(
    store: JanusStore,
    *,
    schedule: RetentionSchedule,
    now: Optional[datetime] = None,
    dry_run: bool = False,
    policy: Optional[RetentionPolicy] = None,
) -> RetentionResult:
    """Apply the schedule's policy at ``now`` and log one ``retention_run`` line."""

    as_of = now if now is not None else datetime.now(timezone.utc)
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    effective = policy if policy is not None else schedule.policy()
    if not effective.rules and effective.default_max_age_days is None:
        raise RetentionScheduleError(
            "no retention policy: add [[retention.rules]] to "
            f"{schedule.source or DEFAULT_SCHEDULE_PATH} or pass --rule / "
            "--default-days; nothing is deleted without one"
        )

    skips = _unmatched(store, effective)
    result = apply_retention(store, as_of=as_of, policy=effective, dry_run=dry_run)
    log_event(
        "retention_run",
        at=as_of.isoformat(),
        schedule=schedule.at,
        timezone=schedule.timezone,
        dry_run=dry_run,
        scanned=result.scanned,
        deleted=result.deleted,
        kept=result.kept,
        by_source=result.by_source,
        skipped=len(skips),
        skipped_ids=[skip.observation_id for skip in skips],
    )
    return result
