"""Scheduled daily brief: a validated config and one run entry point.

The repository ships no daemon. ``config/brief.toml`` records the local time,
the explicit zone, and the entities to render; an outside scheduler calls
``janus briefs run`` at that local time. One invocation renders every entity
once with ``as_of`` pinned to the run instant, writes one JSON document, and
appends exactly one line to the run log.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from time import sleep as _sleep
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional, assert_never, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - optional fallback
        tomllib = None  # type: ignore[assignment]

from ..logging import log_event, redact
from ..memory.alerts import ALERT_KINDS
from ..memory.store import JanusStore

DEFAULT_SCHEDULE_PATH = Path("config/brief.toml")
RUN_LOG_MAX_LINES = 1000
ERROR_MAX_CHARS = 500

_AT_RE = re.compile(r"^(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)$")
_FIXED_ZONE_RE = re.compile(r"^(?P<sign>[+-])(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)$")
_SCHEDULE_KEYS = {
    "at",
    "timezone",
    "entities",
    "output_dir",
    "log",
    "retries",
    "backoff_seconds",
    "targets",
    "job",
    "drift_window_days",
    "drift_baseline_days",
    "drift_min_samples",
    "drift_threshold",
    "alert_kinds",
    "alert_cooldown_minutes",
    "alert_min_severity",
}
RETRY_MAX = 5
BACKOFF_MAX = 60.0
GRACE_MAX = 3600
TARGET_KINDS = ("file",)
#: The job a run renders. ``brief`` is the default; ``brief`` and
#: ``thesis-alert`` are the two kinds that read ``entities``. The other two are
#: the scheduled reports of #433 and #434, and ``thesis-alert`` is #441.
JobKind = Literal["brief", "quality-report", "drift-check", "thesis-alert"]
JOB_KINDS: tuple[JobKind, ...] = (
    "brief",
    "quality-report",
    "drift-check",
    "thesis-alert",
)
JOB_OUTPUT_PREFIX: dict[JobKind, str] = {
    "brief": "brief",
    "quality-report": "quality",
    "drift-check": "drift",
    "thesis-alert": "alerts",
}
DRIFT_WINDOW_MAX = 365
DRIFT_BASELINE_MAX = 730
DRIFT_MIN_SAMPLES_MAX = 10000
DRIFT_WINDOW_DEFAULT = 30
DRIFT_BASELINE_DEFAULT = 90
DRIFT_MIN_SAMPLES_DEFAULT = 20
DRIFT_THRESHOLD_DEFAULT = 0.05
DRIFT_KEYS = (
    "drift_window_days",
    "drift_baseline_days",
    "drift_min_samples",
    "drift_threshold",
)
#: A week, in minutes: longer than the cooldown of any alert this build emits.
ALERT_COOLDOWN_MAX_MINUTES = 10080
ALERT_COOLDOWN_DEFAULT_MINUTES = 1440
ALERT_MIN_SEVERITY_DEFAULT = 0.0
#: Every kind the engine can evaluate; the scheduler reads the engine's tuple
#: rather than a copy, so a kind added there cannot silently become unrunnable.
ALERT_KINDS_DEFAULT: tuple[str, ...] = tuple(ALERT_KINDS)
ALERT_KEYS = (
    "alert_kinds",
    "alert_cooldown_minutes",
    "alert_min_severity",
)

Render = Callable[[str, datetime], dict[str, Any]]


class BriefScheduleError(ValueError):
    """The schedule file cannot be run as written."""


class BriefRunError(RuntimeError):
    """A run failed and its failure line has already been logged."""


class BriefLogError(BriefScheduleError):
    """The run log holds a line that is not a run record."""


@dataclass(frozen=True)
class BriefTarget:
    """One place a finished brief is copied to, atomically."""

    kind: str
    path: Path

    def __post_init__(self) -> None:
        if self.kind not in TARGET_KINDS:
            raise BriefScheduleError(
                f"brief.targets kind must be one of {', '.join(TARGET_KINDS)}, got {self.kind!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "path": str(self.path)}


@dataclass(frozen=True)
class BriefSchedule:
    """A local wall-clock time, its zone, and what to render at it."""

    at: str
    timezone: str
    entities: tuple[str, ...]
    output_dir: Path
    log_path: Path
    source: Optional[str] = None
    retries: int = 0
    backoff_seconds: float = 0.0
    targets: tuple[BriefTarget, ...] = ()
    job: JobKind = "brief"
    drift_window_days: int = DRIFT_WINDOW_DEFAULT
    drift_baseline_days: int = DRIFT_BASELINE_DEFAULT
    drift_min_samples: int = DRIFT_MIN_SAMPLES_DEFAULT
    drift_threshold: float = DRIFT_THRESHOLD_DEFAULT
    alert_kinds: tuple[str, ...] = ALERT_KINDS_DEFAULT
    alert_cooldown_minutes: int = ALERT_COOLDOWN_DEFAULT_MINUTES
    alert_min_severity: float = ALERT_MIN_SEVERITY_DEFAULT

    def __post_init__(self) -> None:
        origin = self.source
        _check_job(self.job, origin)
        if self.job == "drift-check":
            window = _check_drift_days(
                self.drift_window_days, "drift_window_days", DRIFT_WINDOW_MAX, origin
            )
            baseline = _check_drift_days(
                self.drift_baseline_days, "drift_baseline_days", DRIFT_BASELINE_MAX, origin
            )
            _check_min_samples(self.drift_min_samples, origin)
            _check_threshold(self.drift_threshold, origin)
            _check_baseline(window, baseline, origin)
        if self.job == "thesis-alert":
            # Normalised, not only checked: the document renders these values and
            # a list-vs-tuple difference would show up as a payload difference.
            object.__setattr__(
                self, "alert_kinds", _check_alert_kinds(self.alert_kinds, origin)
            )
            object.__setattr__(
                self,
                "alert_cooldown_minutes",
                _check_alert_cooldown(self.alert_cooldown_minutes, origin),
            )
            object.__setattr__(
                self,
                "alert_min_severity",
                _check_alert_severity(self.alert_min_severity, origin),
            )
        if not _AT_RE.match(str(self.at)):
            raise BriefScheduleError(f"brief.at must be HH:MM in 24-hour form, got {self.at!r}")
        if not str(self.timezone).strip():
            raise BriefScheduleError(
                "brief.timezone must be an explicit IANA zone or offset, not a bare local time"
            )
        _resolve_zone(str(self.timezone))
        # The two kinds that read ``entities`` are ``brief`` and
        # ``thesis-alert``: the second one uses them as the entity_ids of every
        # rule, so an empty list would mean a job that can never fire (#441).
        if self.job in {"brief", "thesis-alert"}:
            if not self.entities:
                raise BriefScheduleError("brief.entities must name at least one entity")
            for entity in self.entities:
                if not isinstance(entity, str) or not entity.strip():
                    raise BriefScheduleError(
                        f"brief.entities must contain non-empty strings, got {entity!r}"
                    )
            if len(set(self.entities)) != len(self.entities):
                raise BriefScheduleError("brief.entities contains a duplicate")
        if not str(self.output_dir).strip():
            raise BriefScheduleError("brief.output_dir must not be empty")
        if not str(self.log_path).strip():
            raise BriefScheduleError("brief.log must not be empty")
        origin = self.source or "brief schedule"
        _check_retries(self.retries, origin)
        _check_backoff(self.backoff_seconds, origin)
        for target in self.targets:
            if not isinstance(target, BriefTarget):
                raise BriefScheduleError(
                    f"{origin}: brief.targets entries must be BriefTarget values, got {target!r}"
                )

    @property
    def local_time(self) -> time:
        hour, minute = self.at.split(":", 1)
        return time(int(hour), int(minute))

    @property
    def zone(self) -> tzinfo:
        return _resolve_zone(self.timezone)

    def summary(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "at": self.at,
            "timezone": self.timezone,
            "output_dir": str(self.output_dir),
            "log": str(self.log_path),
            "source": self.source,
        }
        # Only ``brief`` renders entities, so only ``brief`` names them; and only
        # a non-brief run names its job. A run with no job configured therefore
        # writes the same summary bytes it wrote before jobs existed.
        if self.job == "brief":
            data["entities"] = list(self.entities)
        else:
            data["job"] = self.job
        if self.job == "drift-check":
            data["drift_window_days"] = self.drift_window_days
            data["drift_baseline_days"] = self.drift_baseline_days
            data["drift_min_samples"] = self.drift_min_samples
            data["drift_threshold"] = self.drift_threshold
        if self.job == "thesis-alert":
            data["entities"] = list(self.entities)
            data["alert_kinds"] = list(self.alert_kinds)
            data["alert_cooldown_minutes"] = self.alert_cooldown_minutes
            data["alert_min_severity"] = self.alert_min_severity
        # Additive keys stay out of the default summary so a run that configures
        # neither retries nor targets writes the same payload bytes as before.
        if self.retries:
            data["retries"] = self.retries
        if self.backoff_seconds:
            data["backoff_seconds"] = self.backoff_seconds
        if self.targets:
            data["targets"] = [target.to_dict() for target in self.targets]
        return data


@dataclass(frozen=True)
class BriefRun:
    as_of: datetime
    output: Path
    log_path: Path
    entities: tuple[str, ...]
    attempts: int = 1
    job: JobKind = "brief"

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "as_of": _iso_z(self.as_of),
            "output": str(self.output),
            "log": str(self.log_path),
            "entities": list(self.entities),
            "attempts": self.attempts,
        }
        if self.job != "brief":
            data["job"] = self.job
        return data


def _resolve_zone(name: str) -> tzinfo:
    fixed = _FIXED_ZONE_RE.match(name)
    if fixed is not None:
        delta = timedelta(hours=int(fixed.group("hour")), minutes=int(fixed.group("minute")))
        if fixed.group("sign") == "-":
            delta = -delta
        return timezone(delta)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise BriefScheduleError(f"unknown brief.timezone {name!r}: {exc}") from exc


def _iso_z(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_retries(value: object, origin: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= RETRY_MAX:
        raise BriefScheduleError(
            f"{origin}: brief.retries must be an integer in 0..{RETRY_MAX}, got {value!r}"
        )
    return value


def _check_backoff(value: object, origin: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0 <= float(value) <= BACKOFF_MAX
    ):
        raise BriefScheduleError(
            f"{origin}: brief.backoff_seconds must be a number in 0..{int(BACKOFF_MAX)}, "
            f"got {value!r}"
        )
    return float(value)


def _where(origin: Optional[str]) -> str:
    return f"{origin}: " if origin else ""


def _check_job(value: object, origin: Optional[str] = None) -> JobKind:
    if not isinstance(value, str) or value not in JOB_KINDS:
        raise BriefScheduleError(
            f"{_where(origin)}brief.job must be one of {', '.join(JOB_KINDS)}, got {value!r}"
        )
    return cast(JobKind, value)


def _check_drift_days(
    value: object, key: str, maximum: int, origin: Optional[str]
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise BriefScheduleError(
            f"{_where(origin)}brief.{key} must be an integer in 1..{maximum}, got {value!r}"
        )
    return value


def _check_min_samples(value: object, origin: Optional[str]) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= DRIFT_MIN_SAMPLES_MAX
    ):
        raise BriefScheduleError(
            f"{_where(origin)}brief.drift_min_samples must be an integer in "
            f"1..{DRIFT_MIN_SAMPLES_MAX}, got {value!r}"
        )
    return value


def _check_threshold(value: object, origin: Optional[str]) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0 < float(value) <= 1
    ):
        raise BriefScheduleError(
            f"{_where(origin)}brief.drift_threshold must be a number in (0, 1], got {value!r}"
        )
    return float(value)


def _check_baseline(window: int, baseline: int, origin: Optional[str]) -> None:
    """A baseline shorter than the recent window would score the same days twice."""

    if baseline < window:
        raise BriefScheduleError(
            f"{_where(origin)}brief.drift_baseline_days ({baseline}) must be at least "
            f"brief.drift_window_days ({window})"
        )


def _check_alert_kinds(value: object, origin: Optional[str]) -> tuple[str, ...]:
    """A rule set must be a non-empty array of distinct kinds the engine knows."""

    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise BriefScheduleError(
            f"{_where(origin)}brief.alert_kinds must be an array of "
            f"{', '.join(ALERT_KINDS)}, got {value!r}"
        )
    if not value:
        raise BriefScheduleError(
            f"{_where(origin)}brief.alert_kinds must name at least one of "
            f"{', '.join(ALERT_KINDS)}"
        )
    kinds: list[str] = []
    for kind in value:
        if not isinstance(kind, str) or kind not in ALERT_KINDS:
            raise BriefScheduleError(
                f"{_where(origin)}brief.alert_kinds must be one of "
                f"{', '.join(ALERT_KINDS)}, got {kind!r}"
            )
        if kind in kinds:
            raise BriefScheduleError(
                f"{_where(origin)}brief.alert_kinds contains a duplicate: {kind}"
            )
        kinds.append(kind)
    return tuple(kinds)


def _check_alert_cooldown(value: object, origin: Optional[str]) -> int:
    """Minutes, not seconds: the engine takes seconds, the file says minutes."""

    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= ALERT_COOLDOWN_MAX_MINUTES
    ):
        raise BriefScheduleError(
            f"{_where(origin)}brief.alert_cooldown_minutes must be an integer in "
            f"0..{ALERT_COOLDOWN_MAX_MINUTES}, got {value!r}"
        )
    return value


def _check_alert_severity(value: object, origin: Optional[str]) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= 1.0
    ):
        raise BriefScheduleError(
            f"{_where(origin)}brief.alert_min_severity must be a number in [0, 1], "
            f"got {value!r}"
        )
    return float(value)


def _parse_targets(section: dict[str, Any], origin: str) -> tuple[BriefTarget, ...]:
    raw_targets = section.get("targets", [])
    if not isinstance(raw_targets, list):
        raise BriefScheduleError(f"{origin}: brief.targets must be an array of tables")
    targets: list[BriefTarget] = []
    seen: dict[str, int] = {}
    for index, raw in enumerate(raw_targets):
        if not isinstance(raw, dict):
            raise BriefScheduleError(f"{origin}: brief.targets[{index}] must be a table")
        unknown = set(raw) - {"kind", "path"}
        if unknown:
            raise BriefScheduleError(
                f"{origin}: brief.targets[{index}] has unknown key(s) {', '.join(sorted(unknown))}"
            )
        for required in ("kind", "path"):
            if required not in raw:
                raise BriefScheduleError(
                    f"{origin}: brief.targets[{index}] is missing {required!r}"
                )
        kind = raw["kind"]
        if kind not in TARGET_KINDS:
            raise BriefScheduleError(
                f"{origin}: brief.targets[{index}].kind must be one of "
                f"{', '.join(TARGET_KINDS)}, got {kind!r}"
            )
        raw_path = raw["path"]
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise BriefScheduleError(
                f"{origin}: brief.targets[{index}].path must be a non-empty string"
            )
        target_path = Path(raw_path)
        if target_path.exists() and target_path.is_dir():
            raise BriefScheduleError(
                f"{origin}: brief.targets[{index}].path must be a file path, not a directory"
            )
        resolved = str(target_path.resolve())
        if resolved in seen:
            raise BriefScheduleError(
                f"{origin}: brief.targets[{index}].path duplicates "
                f"brief.targets[{seen[resolved]}].path: {raw_path}"
            )
        seen[resolved] = index
        targets.append(BriefTarget(kind=str(kind), path=target_path))
    return tuple(targets)


def load_brief_schedule(path: Optional[Path] = None) -> BriefSchedule:
    """Parse and validate a schedule file; never defaults the zone or the time."""

    schedule_path = Path(path) if path is not None else DEFAULT_SCHEDULE_PATH
    origin = str(schedule_path)
    if not schedule_path.exists():
        raise BriefScheduleError(f"schedule file not found: {origin}")
    if tomllib is None:  # pragma: no cover - only on minimal Python builds
        raise BriefScheduleError("TOML schedule requires Python 3.11+ or the 'tomli' package")
    with schedule_path.open("rb") as handle:
        try:
            payload = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise BriefScheduleError(f"{origin}: invalid TOML: {exc}") from exc

    section = payload.get("brief")
    if not isinstance(section, dict):
        raise BriefScheduleError(f"{origin}: missing [brief] table")
    unknown = set(section) - _SCHEDULE_KEYS
    if unknown:
        raise BriefScheduleError(
            f"{origin}: [brief] has unknown key(s) {', '.join(sorted(unknown))}"
        )
    declared = _check_job(section.get("job", "brief"), origin)
    for required in ("at", "timezone", "output_dir", "log"):
        if required not in section:
            raise BriefScheduleError(f"{origin}: [brief] is missing {required!r}")
    if declared in {"brief", "thesis-alert"}:
        if "entities" not in section:
            raise BriefScheduleError(f"{origin}: [brief] is missing 'entities'")
    elif "entities" in section:
        # Refused by name rather than ignored: a file that names entities for a
        # job that renders none is a mistake, and silently dropping it hides it.
        raise BriefScheduleError(f"{origin}: brief.entities is not used by job {declared}")
    unused = sorted(set(section) & set(DRIFT_KEYS))
    if unused and declared != "drift-check":
        raise BriefScheduleError(
            f"{origin}: brief.{unused[0]} is not used by job {declared}"
        )
    unused_alert = sorted(set(section) & set(ALERT_KEYS))
    if unused_alert and declared != "thesis-alert":
        raise BriefScheduleError(
            f"{origin}: brief.{unused_alert[0]} is not used by job {declared}"
        )

    entities = section.get("entities", [])
    if not isinstance(entities, list):
        raise BriefScheduleError(f"{origin}: brief.entities must be an array")
    output_dir = str(section["output_dir"])
    log_path = str(section["log"])
    for field, raw in (("output_dir", output_dir), ("log", log_path)):
        if not raw.strip():
            raise BriefScheduleError(f"{origin}: brief.{field} must not be empty")
    if Path(output_dir).exists() and not Path(output_dir).is_dir():
        raise BriefScheduleError(
            f"{origin}: brief.output_dir must be a directory, not a file"
        )
    if Path(log_path).is_dir():
        raise BriefScheduleError(f"{origin}: brief.log must be a file, not a directory")
    return BriefSchedule(
        at=str(section["at"]),
        timezone=str(section["timezone"]),
        entities=tuple(str(entity) for entity in entities),
        output_dir=Path(output_dir),
        log_path=Path(log_path),
        source=origin,
        retries=_check_retries(section.get("retries", 0), origin),
        backoff_seconds=_check_backoff(section.get("backoff_seconds", 0.0), origin),
        targets=_parse_targets(section, origin),
        job=declared,
        # Left unvalidated here: ``__post_init__`` runs the same checks with the
        # file path as origin, so the message is identical and there is one gate.
        drift_window_days=section.get("drift_window_days", DRIFT_WINDOW_DEFAULT),
        drift_baseline_days=section.get("drift_baseline_days", DRIFT_BASELINE_DEFAULT),
        drift_min_samples=section.get("drift_min_samples", DRIFT_MIN_SAMPLES_DEFAULT),
        drift_threshold=section.get("drift_threshold", DRIFT_THRESHOLD_DEFAULT),
        alert_kinds=section.get("alert_kinds", ALERT_KINDS_DEFAULT),
        alert_cooldown_minutes=section.get(
            "alert_cooldown_minutes", ALERT_COOLDOWN_DEFAULT_MINUTES
        ),
        alert_min_severity=section.get(
            "alert_min_severity", ALERT_MIN_SEVERITY_DEFAULT
        ),
    )


def _wall_clock_instants(day: date, local_time: time, zone: tzinfo) -> list[datetime]:
    """Every UTC instant at which the wall clock reaches ``local_time`` on ``day``.

    A fall-back day reaches it twice: ``fold=0`` names the first (still-DST)
    occurrence and ``fold=1`` the second, later one. A spring-forward day does
    not reach it at all: there ``fold=1`` resolves *earlier* than ``fold=0``, so
    that instant is not a second arrival and is not offered.
    """

    first = datetime.combine(day, local_time, tzinfo=zone).astimezone(timezone.utc)
    second = (
        datetime.combine(day, local_time, tzinfo=zone)
        .replace(fold=1)
        .astimezone(timezone.utc)
    )
    instants = [first]
    if second > first:
        instants.append(second)
    return instants


def next_run(schedule: BriefSchedule, *, now: datetime) -> datetime:
    """The next UTC instant at which the local wall clock reaches the schedule."""

    _require_aware(now, "now")
    clock = now.astimezone(timezone.utc)
    zone = schedule.zone
    local_day = clock.astimezone(zone).date()
    for offset in range(0, 3):
        for candidate in _wall_clock_instants(
            local_day + timedelta(days=offset), schedule.local_time, zone
        ):
            if candidate > clock:
                return candidate
    raise BriefScheduleError("could not resolve the next brief run")  # pragma: no cover


def previous_run(schedule: BriefSchedule, *, now: datetime) -> datetime:
    """The most recent UTC instant at which the local wall clock reached the schedule."""

    _require_aware(now, "now")
    clock = now.astimezone(timezone.utc)
    zone = schedule.zone
    local_day = clock.astimezone(zone).date()
    for offset in range(0, 3):
        instants = _wall_clock_instants(
            local_day - timedelta(days=offset), schedule.local_time, zone
        )
        for candidate in reversed(instants):
            if candidate <= clock:
                return candidate
    raise BriefScheduleError("could not resolve the previous brief run")  # pragma: no cover


def _require_aware(stamp: datetime, label: str) -> None:
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise BriefScheduleError(f"{label} must be timezone-aware")


def _short_error(exc: BaseException) -> str:
    text = redact(" ".join(str(exc).split())) or exc.__class__.__name__
    return text[:ERROR_MAX_CHARS]


def _append_log(path: Path, line: str, max_lines: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    if max_lines < 1:
        raise BriefScheduleError("max_log_lines must be at least 1")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) <= max_lines:
        return
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _default_renderer(store: JanusStore) -> Render:
    from ..mcp.service import JanusService

    service = JanusService(store)

    def render(entity_id: str, as_of: datetime) -> dict[str, Any]:
        return service.brief(entity_id, as_of)

    return render


def _dump_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, default=str, allow_nan=False) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` through a sibling temp, so no partial file is ever visible."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _write_output(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, _dump_payload(payload))


class _DeliveryError(RuntimeError):
    """A configured target could not be written; carries the results so far."""

    def __init__(self, message: str, entries: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.entries = entries


def _deliver(targets: tuple[BriefTarget, ...], text: str) -> list[dict[str, Any]]:
    """Copy ``text`` to every target, recording one result per target.

    A failed target does not stop the rest: every configured target is attempted
    and appears in the result, so nothing is skipped silently. The run fails
    afterwards, naming the first target that failed.
    """

    entries: list[dict[str, Any]] = []
    first_failure: Optional[str] = None
    for target in targets:
        try:
            _atomic_write_text(target.path, text)
        except Exception as exc:
            error = _short_error(exc)
            entries.append(
                {"kind": target.kind, "path": str(target.path), "status": "failed", "error": error}
            )
            if first_failure is None:
                first_failure = f"target {target.path}: {error}"
            continue
        entries.append({"kind": target.kind, "path": str(target.path), "status": "ok"})
    if first_failure is not None:
        raise _DeliveryError(first_failure, entries)
    return entries


def _log_line(
    stamp: datetime,
    attempt: int,
    record_attempt: bool,
    *,
    status: str,
    error: Optional[str] = None,
    output: Optional[str] = None,
    targets: int = 0,
    job: JobKind = "brief",
    sources: Optional[int] = None,
    drift: Optional[bool] = None,
    cohorts: Optional[int] = None,
    alerts: Optional[int] = None,
    suppressed: Optional[int] = None,
    recorded: Optional[int] = None,
) -> str:
    record: dict[str, Any] = {"at": _iso_z(stamp), "status": status}
    if record_attempt:
        record["attempt"] = attempt
    if error is not None:
        record["error"] = error
    if output is not None:
        record["output"] = output
    if targets:
        record["targets"] = targets
    # A brief line keeps its exact bytes: a pre-jobs log stays readable by the
    # same reader and a new brief run appends the line it appended before.
    if job != "brief":
        record["job"] = job
    for key, value in (
        ("sources", sources),
        ("drift", drift),
        ("cohorts", cohorts),
        ("alerts", alerts),
        ("suppressed", suppressed),
        ("recorded", recorded),
    ):
        if value is not None:
            record[key] = value
    return json.dumps(record, sort_keys=True)


def _record_attempt(
    schedule: BriefSchedule,
    stamp: datetime,
    attempt: int,
    record_attempt: bool,
    max_log_lines: int,
    *,
    status: str,
    error: Optional[str] = None,
    output: Optional[str] = None,
    entities: Optional[int] = None,
    targets: int = 0,
    sources: Optional[int] = None,
    drift: Optional[bool] = None,
    cohorts: Optional[int] = None,
    alerts: Optional[int] = None,
    suppressed: Optional[int] = None,
    recorded: Optional[int] = None,
) -> None:
    """Write this attempt's one run-log line and its structured event."""

    job = schedule.job
    _append_log(
        schedule.log_path,
        _log_line(
            stamp,
            attempt,
            record_attempt,
            status=status,
            error=error,
            output=output,
            targets=targets,
            job=job,
            sources=sources,
            drift=drift,
            cohorts=cohorts,
            alerts=alerts,
            suppressed=suppressed,
            recorded=recorded,
        ),
        max_log_lines,
    )
    fields: dict[str, Any] = {
        "at": _iso_z(stamp),
        "status": status,
        "attempt": attempt,
        "schedule": schedule.source,
    }
    if job != "brief":
        fields["job"] = job
    for key, value in (
        ("error", error),
        ("output", output),
        ("entities", entities),
        ("sources", sources),
        ("drift", drift),
        ("cohorts", cohorts),
        ("alerts", alerts),
        ("suppressed", suppressed),
        ("recorded", recorded),
    ):
        if value is not None:
            fields[key] = value
    if targets:
        fields["targets"] = targets
    log_event("brief_run", **fields)


def _refuse_output_target(schedule: BriefSchedule, output: Path) -> None:
    for target in schedule.targets:
        if target.path.resolve() == output.resolve():
            raise BriefScheduleError(
                f"brief target {target.path} is the run output file; choose another path"
            )


def _parse_run_record(path: Path, number: int, line: str) -> dict[str, Any]:
    def refuse() -> BriefLogError:
        return BriefLogError(f"brief run log {path} line {number} is not a run record")

    try:
        record = json.loads(line)
    except json.JSONDecodeError as exc:
        raise refuse() from exc
    if not isinstance(record, dict):
        raise refuse()
    status = record.get("status")
    if not isinstance(status, str) or not status.strip():
        raise refuse()
    raw_at = record.get("at")
    if not isinstance(raw_at, str):
        raise refuse()
    try:
        parsed = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise refuse() from exc
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        raise refuse()
    # Absent means ``brief``: every line written before jobs existed is a brief.
    job = record.get("job", "brief")
    if not isinstance(job, str) or not job.strip():
        raise refuse()
    return record


def read_run_status(
    schedule: BriefSchedule,
    *,
    as_of: datetime,
    grace_seconds: int = 0,
    max_log_lines: int = RUN_LOG_MAX_LINES,
) -> dict[str, Any]:
    """Report the last run, the next due instant and whether the last one is overdue.

    Read-only: this never appends a log line and never writes an output file.
    """

    _require_aware(as_of, "as_of")
    if (
        isinstance(grace_seconds, bool)
        or not isinstance(grace_seconds, int)
        or not 0 <= grace_seconds <= GRACE_MAX
    ):
        raise BriefScheduleError(
            f"grace_seconds must be an integer in 0..{GRACE_MAX}, got {grace_seconds!r}"
        )
    log_path = schedule.log_path
    lines = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    records = [_parse_run_record(log_path, number, line) for number, line in enumerate(lines, 1)]
    clock = as_of.astimezone(timezone.utc)
    previous = previous_run(schedule, now=clock)
    upcoming = next_run(schedule, now=clock)
    last = records[-1] if records else None
    overdue, missed = _judge_last(last, previous, grace_seconds)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        grouped.setdefault(str(record.get("job", "brief")), []).append(record)
    known: set[str] = set(grouped) | {schedule.job}
    kinds: list[str] = [kind for kind in JOB_KINDS if kind in known]
    kinds.extend(sorted(known - set(kinds)))
    by_job: dict[str, dict[str, Any]] = {}
    for kind in kinds:
        entries = grouped.get(kind, [])
        job_overdue, job_missed = _judge_last(
            entries[-1] if entries else None, previous, grace_seconds
        )
        by_job[kind] = {
            "last": entries[-1] if entries else None,
            "overdue": job_overdue,
            "missed_by_seconds": job_missed,
        }
    return {
        "as_of": _iso_z(clock),
        "last": last,
        "prev_run": _iso_z(previous),
        "next_run": _iso_z(upcoming),
        "overdue": overdue,
        "missed_by_seconds": missed,
        "truncated": len(lines) >= max_log_lines,
        "schedule": schedule.summary(),
        "by_job": by_job,
    }


def _judge_last(
    record: Optional[dict[str, Any]], previous: datetime, grace_seconds: int
) -> tuple[bool, Optional[int]]:
    """Whether ``record`` missed the most recent scheduled instant, and by how long."""

    if record is None:
        return True, None
    last_at = datetime.fromisoformat(str(record["at"]).replace("Z", "+00:00"))
    if last_at >= previous - timedelta(seconds=grace_seconds):
        return False, None
    return True, max(0, int((previous - last_at).total_seconds()))


def _build_document(
    store: JanusStore,
    schedule: BriefSchedule,
    as_of: datetime,
    entities: tuple[str, ...],
    draw: Optional[Render],
) -> tuple[dict[str, Any], dict[str, Any], Optional[Callable[[], dict[str, int]]]]:
    """Build one job's document, its log counts, and any deferred store effect.

    The third element is the one job that has a store effect (`thesis-alert`)
    handing back a callable the caller runs *after* the write succeeds. Ordering
    is the caller's job on purpose: only the caller knows whether a document
    reached the disk, and a store effect that outran the document is exactly the
    bug #536 fixes.
    """

    if schedule.job == "brief":
        if draw is None:  # pragma: no cover - the caller only builds this job's renderer
            raise RuntimeError("brief job was built without a renderer")
        results = [
            {"entity_id": entity_id, "brief": draw(entity_id, as_of)} for entity_id in entities
        ]
        payload = {
            "as_of": _iso_z(as_of),
            "briefs": results,
            "schedule": schedule.summary(),
        }
        return payload, {"entities": len(entities)}, None
    if schedule.job == "quality-report":
        from .quality_job import build_quality_document

        payload = build_quality_document(store, schedule, as_of=as_of)
        return payload, {"sources": len(payload["sources"])}, None
    if schedule.job == "drift-check":
        from .drift_job import build_drift_document

        payload = build_drift_document(store, schedule, as_of=as_of)
        return payload, {
            "drift": payload["status"] == "drift",
            "cohorts": len(payload["by_horizon"]),
        }, None
    if schedule.job == "thesis-alert":
        from .alert_job import build_alert_document

        return build_alert_document(store, schedule, as_of=as_of, entities=entities)
    # Static exhaustiveness: ``assert_never``'s argument must be ``Never``, so a
    # kind added to ``JobKind`` without a branch above is a mypy error. At run
    # time the value can still be forged past ``_check_job``; the ``ValueError``
    # names that kind instead of building a drift document for it.
    if TYPE_CHECKING:
        assert_never(schedule.job)
    raise ValueError(f"unknown job kind: {schedule.job!r}")


def run_scheduled_brief(
    store: JanusStore,
    *,
    schedule: BriefSchedule,
    now: Optional[datetime] = None,
    render: Optional[Render] = None,
    max_log_lines: int = RUN_LOG_MAX_LINES,
    sleep: Optional[Callable[[float], None]] = None,
) -> BriefRun:
    """Render one job, retrying a failed attempt up to ``brief.retries``.

    Every attempt appends exactly one typed run-log line; the wait between
    attempts goes through the injected ``sleep`` so a test never waits. The
    retry, delivery and log pipeline is the same for all three jobs — only the
    document and the counts on the line differ.
    """

    as_of = now if now is not None else datetime.now(timezone.utc)
    _require_aware(as_of, "now")
    stamp = as_of.astimezone(timezone.utc)
    job = schedule.job
    prefix = JOB_OUTPUT_PREFIX.get(job)
    if prefix is None:  # pragma: no cover - only a forged schedule reaches this
        raise BriefRunError(f"unknown job kind: {job!r}")
    entities = tuple(sorted(schedule.entities))
    output = schedule.output_dir / (
        f"{prefix}-{stamp.strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    _refuse_output_target(schedule, output)
    draw: Optional[Render] = None
    if job == "brief":
        draw = render if render is not None else _default_renderer(store)
    wait = sleep if sleep is not None else _sleep
    attempts = schedule.retries + 1
    record_attempt = attempts > 1
    target_count = len(schedule.targets)

    def _failed(exc: Exception, attempt: int) -> None:
        """Record a failed attempt's one log line, then retry or raise.

        Returns when another attempt follows, raises the typed error when this
        was the last one. Every way an attempt can fail goes through here — the
        document build, the write, and the deferred store commit — because a
        failure that skips the log is the bug #546 fixes, and because the retry
        policy has to see it to run.
        """

        error = _short_error(exc)
        _record_attempt(
            schedule,
            stamp,
            attempt,
            record_attempt,
            max_log_lines,
            status="failed",
            error=error,
            targets=target_count,
        )
        if attempt < attempts:
            delay = schedule.backoff_seconds * (2 ** (attempt - 1))
            if delay > 0:
                wait(delay)
            return
        if attempts == 1:
            raise BriefRunError(f"{job} run failed: {error}") from exc
        raise BriefRunError(f"{job} run failed after {attempts} attempt(s): {error}") from exc

    for attempt in range(1, attempts + 1):
        try:
            payload, ok_fields, commit = _build_document(
                store, schedule, stamp, entities, draw
            )
            _write_output(output, payload)
        except Exception as exc:
            _failed(exc, attempt)
            continue

        if target_count:
            try:
                payload["delivery"] = _deliver(schedule.targets, _dump_payload(payload))
                _write_output(output, payload)
            except _DeliveryError as exc:
                payload["delivery"] = exc.entries
                try:
                    _write_output(output, payload)
                except Exception:  # noqa: S110  # pragma: no cover - the first write is the evidence
                    pass
                message = _short_error(exc)
                _record_attempt(
                    schedule,
                    stamp,
                    attempt,
                    record_attempt,
                    max_log_lines,
                    status="failed",
                    error=message,
                    targets=target_count,
                )
                raise BriefRunError(f"{job} delivery failed: {message}") from exc
            except Exception as exc:
                message = _short_error(exc)
                _record_attempt(
                    schedule,
                    stamp,
                    attempt,
                    record_attempt,
                    max_log_lines,
                    status="failed",
                    error=message,
                    targets=target_count,
                )
                raise BriefRunError(f"{job} delivery record failed: {message}") from exc

        # The document exists, so the job's store effect is allowed to happen.
        # A run that never wrote one keeps `alert_state` untouched (#536).
        if commit is not None:
            try:
                ok_fields.update(commit())
            except Exception as exc:
                # A store that fails here is an attempt failure like any other:
                # left to escape, it arrives untyped, with no log line and no
                # retry, because this call sits outside the attempt's `try`
                # (#546). The order is unchanged — the write still came first.
                #
                # The failed commit can still have left its INSERTs pending in
                # the connection; roll them back so the next attempt or the
                # next run on this store does not see an alert that no
                # document records (#591). A rollback that fails must not
                # mask the commit error, so it is swallowed.
                try:
                    store.connection.rollback()
                except Exception:  # noqa: S110  # a failing rollback must not mask the commit error
                    pass
                _failed(exc, attempt)
                continue

        _record_attempt(
            schedule,
            stamp,
            attempt,
            record_attempt,
            max_log_lines,
            status="ok",
            output=str(output),
            targets=target_count,
            **ok_fields,
        )
        return BriefRun(
            as_of=stamp,
            output=output,
            log_path=schedule.log_path,
            entities=entities,
            attempts=attempt,
            job=job,
        )
    raise BriefRunError(f"{job} run failed: no attempt was made")  # pragma: no cover
